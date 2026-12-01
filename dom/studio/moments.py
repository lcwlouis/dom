"""Good moments for studio media (v0.9.5): code decides that a turn is one, and the turn note says so plainly.

With `studio.spontaneity = "often"` the model was still choosing text every time, because nothing ever marked a moment
as right for a voice note or a photo. `good_moment` reads the turn (who wrote, what they wrote, whether Dom already
spoke today) and names the moment, or None; `NudgeGate` keeps the nudge itself rare: at most one per chat every
NUDGE_SPACING, and then only on a draw. The kinds offered, their limits and gaps, the spend cap, the privacy screen
and the private-reply rule are the studio policy's as always: a nudge only says that a kind already offered fits now.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone, tzinfo
from random import Random
from typing import Literal

from dom.actions import asks_for_media
from dom.models import Scope, StoredMessage
from dom.store import Store
from dom.style import asks, asks_for_detail

Moment = Literal["greeting", "day", "photo", "relaxed", "opener"]

NUDGE_SPACING = timedelta(hours=3)  # at most one nudge per chat in this long, whether or not Dom took it
# The draw a good moment must also pass, by scope: a group hears a nudge half as often (its media limits are lower too).
NUDGE_CHANCE: dict[Scope, float] = {"owner_dm": 0.5, "friend_dm": 0.5, "group": 0.25}
RELAXED_GAP = timedelta(hours=3)  # a relaxed chat is a good moment once Dom has sent no studio media here for this long
RELAXED_MAX_CHARS = 160  # longer messages are someone telling or asking something, not easy back-and-forth
NUDGE_KEY = "studio:nudge:"  # + chat id: when a turn in this chat last claimed a nudge

_ONE = r"[\s!.,~]*\?*[\s!.,~]*"  # the punctuation that ends a social phrase, so its "?" doesn't read as a question
# A hello opening the message: "hey", "morning!", "gm", "yo what's up".
_HELLO = re.compile(
    r"^\s*(?:hi+|hey+|heya|hello+|hallo|hiya|howdy|yo+|sup|wassup|gm|g'?morning|good\s+(?:morning|afternoon|evening)"
    r"|morning+|evening)\b" + _ONE,
    re.IGNORECASE,
)
# Asking after Dom, anywhere in the message: "how are you", "how's your day", "wyd", "what are you up to".
_SOCIAL = re.compile(
    r"\b(?:how\s+(?:are|r)\s+(?:you|u|ya)(?:\s+doing)?|how're\s+you|how\s+(?:is|was|'s|s)\s+(?:it\s+going|things)"
    r"|hows\s+(?:it\s+going|things)|what'?s\s+up|whats\s+up|sup)\b" + _ONE,
    re.IGNORECASE,
)
_DAY = re.compile(
    r"\b(?:how\s*(?:'s|s|\s+is|\s+was|\s+did)\s+(?:your|ur|ya)\s+(?:day|morning|afternoon|evening|night|weekend|week)"
    r"(?:\s+go(?:ing)?)?"
    r"|what\s*(?:'s|s|\s+is|\s+are|\s+r)?\s+(?:you|u|ya)\s+(?:up\s+to|doing|been\s+up\s+to|been\s+doing)(?:\s+today|\s+now)?"
    r"|what\s+(?:did|have|'ve)\s+(?:you|u)\s+(?:do|been\s+(?:up\s+to|doing)|get\s+up\s+to)(?:\s+today)?"
    r"|where\s+(?:are|r)\s+(?:you|u)(?:\s+now)?|wyd|wru|hbu|wbu|what\s+about\s+(?:you|u)|and\s+(?:you|u))\b" + _ONE,
    re.IGNORECASE,
)
# Conversational lead-ins a question can follow: "quick question:", "btw", "oh and", "ok so".
_LEAD_IN = (
    r"(?:(?:quick|random|small|dumb|silly|serious|real|honest)\s+)?(?:question|q)|btw|by\s+the\s+way|fyi|ps|so|ok(?:ay)?"
    r"|oh+|ah+|hm+|um+|uh+|also|and|but|anyway|anyways|wait|actually|well|lol|lmao|haha+"
)
# A question with no question mark: "can you check…", "what time is it", "do you know…", at the start of a clause or
# after lead-ins ("quick question: what is…", "btw where do you live").
_QUESTION_START = re.compile(
    rf"(?:^|[.!?:;\n])\s*(?:(?:{_LEAD_IN})\b[\s,:;\u2013\u2014-]*)*"
    r"(?:what|when|where|which|who|whom|whose|why|how|is|are|was|were|do|does|did|can|could|would|will"
    r"|should|shall|have|has)\b",
    re.IGNORECASE,
)


def _local(stamp: str, tz: tzinfo) -> datetime:
    instant = datetime.fromisoformat(stamp)
    return (instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)).astimezone(tz)


def _photo(message: StoredMessage) -> bool:
    try:
        return bool(message.media_json) and json.loads(message.media_json).get("kind") == "photo"
    except (ValueError, AttributeError):
        return False


def factual(text: str) -> bool:
    """Whether the messages answered ask a question other than asking after Dom ("how are you", "wyd")."""
    rest = _DAY.sub(" ", _SOCIAL.sub(" ", _HELLO.sub(" ", text)))
    return bool(asks(rest) or _QUESTION_START.search(rest.strip()))


def good_moment(
    newest: StoredMessage | None, answered: str, window: Sequence[StoredMessage], now: datetime, tz: tzinfo,
    *, opener: bool = False, busy: bool = False, private_offered: bool = False, last_media: datetime | None = None,
) -> Moment | None:
    """The kind of good moment this turn is for a voice note or a photo, or None.

    Good: Dom texting first (`opener`), a hello or Dom's first exchange of the day in this chat, someone asking what
    he's up to or how his day went, someone sharing a photo, or a relaxed chat with no studio media from Dom here for
    RELAXED_GAP. Never: a busy turn (task mode, a skill, a document, a goal check-in), a turn that may answer
    privately, a bot's message, a factual question or a request for detail, or someone asking for media (Dom sends it
    then anyway: that is not a moment of his own). `answered` is every unread message the turn answers."""
    if busy or private_offered:
        return None
    if opener:
        return "opener" if newest is None else None
    if newest is None or newest.role != "user" or newest.is_bot:
        return None
    text = answered or newest.text or ""
    if asks_for_media(text) or factual(text) or asks_for_detail(text):
        return None
    today = now.astimezone(tz).date()
    spoke_today = any(m.role == "assistant" and _local(m.created_at, tz).date() == today for m in window)
    if _HELLO.search(text) or _SOCIAL.search(text) or not spoke_today:
        return "greeting"
    if _DAY.search(text):
        return "day"
    if _photo(newest):
        return "photo"
    if len(text.strip()) <= RELAXED_MAX_CHARS and (last_media is None or now - last_media >= RELAXED_GAP):
        return "relaxed"
    return None


class NudgeGate:
    """The nudge's own rate limit: one per chat per NUDGE_SPACING (kept in the store, so a restart doesn't reset it),
    and a draw of NUDGE_CHANCE for the chat's scope."""

    def __init__(self, store: Store, rng: Random):
        self.store, self.rng = store, rng

    async def claim(self, chat_id: int, scope: Scope, now: datetime) -> bool:
        """Whether this turn may nudge. A True has already started the chat's spacing in the store, before the nudge
        reaches any note, so two turns at once (an opener and a reply, or a reply composed again after it was
        superseded) never both nudge inside one spacing. The window is kept even when the nudged turn ends up sending
        nothing: a nudge lost now and then is the safe side of that trade."""
        key = f"{NUDGE_KEY}{chat_id}"
        last = await self.store.kv_get(key)
        if last is not None:
            try:
                if now - datetime.fromisoformat(last) < NUDGE_SPACING:
                    return False
            except (TypeError, ValueError):  # an unreadable stamp: treat it as never, rather than never nudge again
                pass
        if self.rng.random() >= NUDGE_CHANCE[scope]:
            return False
        # Compare and set on the stamp just read: of two turns that read the same one, exactly one wins.
        stamp = now.isoformat()
        return await (self.store.kv_claim(key, stamp) if last is None else self.store.kv_swap(key, last, stamp))
