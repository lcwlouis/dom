"""Translate a Jev decision about the recent window into a chat action."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal
from xml.sax.saxutils import escape, quoteattr

from dom.home import Home
from dom.jev import CALIBRATED, JevClient, probability

Action = Literal["reply", "react", "ignore"]
DEFAULT_ACTION_CONFIDENCE = 0.35
# Staying silent also needs Jev's probability of ignore at IGNORE_MIN, and at OWNER_DM_IGNORE_MIN in the owner's DM,
# where a message should get an answer unless it clearly needs none. Live (10 Dec, synthetic chats): sign-offs in a DM
# ("ok thanks", "night!") came back at 0.87-0.90, two friends talking between themselves in a group at 0.72-0.81, and
# the owner's direct question that was ignored (LD4) at 0.59.
IGNORE_MIN = 0.65
OWNER_DM_IGNORE_MIN = 0.85
_ACTION_CRITERIA = {
    "reply": "Write a reply; he is addressed or has something worth adding.",
    "react": "Just react with an emoji; acknowledgement or a goodbye is enough.",
    "ignore": "Stay silent; nothing for him here, or the conversation is already over.",
}
# A group has its own question: talk between people is theirs, and silence is the default. DMs keep the one above.
_GROUP_ACTION_INSTRUCTIONS = (
    "This is a group chat. What should Dom do with the newest messages? Stay silent unless there is a clear reason to "
    "join in. The more of the recent talking Dom has already done, the better that reason has to be."
)
_GROUP_ACTION_CRITERIA = {
    "reply": (
        "Someone wants an answer from Dom (called him by name, tagged him, replied to him or is clearly following up with him), or "
        "he has fresh, useful help nobody has given, or an important correction."
    ),
    "react": "Just react with an emoji: a small nod is welcome and words would add nothing.",
    "ignore": (
        "Stay silent: people are talking between themselves, the point is already answered, it is only an "
        "acknowledgment, or the conversation is winding down or over. A passing mention alone needs no answer, and "
        "neither does more talk about a point Dom has already made or anything after someone told him to stop."
    ),
}
_DONE_CRITERIA = {
    "yes": "The latest message completes the thought or request. Dom can answer now.",
    "no": "The sender looks likely to send a continuation, more details or an attachment shortly.",
}
_LONG_CRITERIA = {
    "yes": "The latest request needs research, a tool, a task or substantial thinking.",
    "no": "A quick conversational answer is enough, or the sender has not made a request yet.",
}
# How much Dom thinks before he answers (adaptive effort §3.1), from Jev's probability of each level: off at
# EFFORT_OFF_MIN, deep at EFFORT_DEEP_MIN. Anything else, or no answer, is light (dom.effort). Live (10 Dec, synthetic
# chats), hard questions (a job offer, an asyncio bug, a loan) put deep at 0.65-0.84 with confidence 0.53-0.79; nothing
# easy put it above 0.14. Small talk puts off at 0.86-1.
_EFFORT_CRITERIA = {
    "off": "Small talk, banter, a greeting, a reaction, or anything Dom can answer from the conversation as it stands.",
    "light": "It needs a fact, a lookup, a tool, a plan or a few steps.",
    "deep": (
        "A hard problem: careful reasoning, maths, code, a decision with trade-offs, or an answer where a mistake would "
        "matter."
    ),
}
# Phase 2 (§3.6, `[dispatch] think_more`): answer now at light, then think it through at deep and follow up only if
# that adds something. now_then_more is offered only with think_more on. A light turn takes the second look when
# now_then_more and deep together reach THINK_MORE_MIN: live, now_then_more alone never topped 0.38, and together they
# were 0.42-0.56 on a long ramble and a lease-or-buy sum, at most 0.17 on anything quick.
_THINK_MORE_CRITERIA = {
    **_EFFORT_CRITERIA,
    "now_then_more": "A good quick answer is possible now, but a careful second look would add real value.",
}
EFFORT_OFF_MIN = 0.70
EFFORT_DEEP_MIN = 0.55
THINK_MORE_MIN = 0.35
# Whether a group follow-up from that second look adds something (§3.6 group gate); taken only at FOLLOW_UP_MIN.
_FOLLOW_UP_CRITERIA = {
    "adds": "It corrects, completes or substantially adds to what Dom just said, and the group would want to read it.",
    "nothing": "It repeats or rephrases what Dom already said, adds little, or would be one message too many here.",
}
FOLLOW_UP_MIN = 0.70
# Is someone trying to reach the owner (cross-chat initiative §2.2)? Taken at the shared cut-off (`CALIBRATED`): talking
# about him is not asking for him. `urgent` is taken at any confidence: a ping goes to the owner alone, and live Jev
# called a landlord at his door urgent at only 0.52-0.58. Asking Dom to check with him, and asking what he wants, are
# named: without them live Jev said no (0.46) to "can u check if kian saw my text" and asking at only 0.38 to "does
# kian want me to keep a bowl for him" (LS-9); with them, asking at 0.91 and 0.66-0.70, and talk about him stayed no.
ForOwner = Literal["no", "asking", "urgent"]
FOR_OWNER_MIN = CALIBRATED
_FOR_OWNER_CRITERIA = {
    "no": (
        "Nobody in the newest messages is trying to reach the owner. Talking about him, joking about him, or replying "
        "to him in a conversation he is part of is not that."
    ),
    "asking": (
        "Someone in the newest messages wants the owner: asks for him, asks whether he is coming or around, asks Dom to "
        "check with him or pass something on to him, or waits on an answer only he can give (what he wants, whether he "
        "saw something, whether he is still doing something)."
    ),
    "urgent": "Someone needs the owner now: an emergency, or something that cannot wait an hour.",
}
NO_SKILL = "(none)"  # not a valid skill name (names are lowercase words and hyphens), so it never collides
SKILL_CHOICES = 30  # skills offered to Jev; the chat prompt names the same number
_STAY_CRITERIA = {
    "no": "Nothing suggests more is coming; the conversation is winding down or is over.",
    "a_little": "The conversation is still going or something is unfinished: another ten minutes fits.",
    "a_while": "A lively back-and-forth or work in progress: Dom would happily stay another half hour.",
}
STAY_MINUTES = {"no": 0, "a_little": 10, "a_while": 30}
# Only choices supported by Telegram's ReactionTypeEmoji.
_EMOJI_CRITERIA = {
    "🤣": "Something is funny.",
    "❤": "Warmth, support or affection.",
    "💯": "Strong agreement; facts.",
    "🗿": "Deadpan or unimpressed.",
    "🔥": "Impressed or excited.",
    "👍": "Acknowledgement or agreement.",
    "🤡": "Playful teasing about something foolish.",
    "😭": "Overwhelmed, sad, or laughing hard.",
    "👀": "Curious, intrigued, or watching.",
    "😁": "Grinning; light amusement.",
    "🤔": "Thinking it over; not sure.",
    "🤨": "Skeptical; that sounds off.",
    "🤯": "Mind blown.",
    "😱": "Shocked.",
    "😢": "Sad or sympathetic.",
    "💔": "Heartbroken; that hurts.",
    "🎉": "Celebrating good news.",
    "👏": "Applause; well done.",
    "🙏": "Thanks, or please.",
    "🤝": "Deal; agreed.",
    "🫡": "On it; yes boss.",
    "😎": "Smug or cool.",
    "🤓": "Nerdy or pedantic.",
    "🥱": "Bored.",
    "😴": "Sleepy.",
    "😐": "Unamused; meh.",
    "🤷": "Shrug; no idea.",
    "🙈": "Can't look; cringe.",
    "😈": "Mischievous.",
}


@dataclass(frozen=True)
class Triage:
    action: Action | None
    emoji: str | None
    kapoh: float | None
    confident: bool
    confidence: float | None = None
    done: str | None = None
    done_confidence: float | None = None
    likely_long: bool = False
    skill: str | None = None  # the approved skill Jev judged this conversation needs; None for no skill or no choice
    for_owner: ForOwner | None = None  # whether someone is trying to reach the owner, when asked; None for no answer
    for_owner_confidence: float | None = None
    effort: str | None = None  # Jev's raw effort choice (off, light, deep or now_then_more); None for no answer
    effort_confidence: float | None = None
    effort_probabilities: dict[str, float] | None = None  # per offered level; from the confidence if Jev gave none

    def _effort_chance(self, level: str) -> float:
        answer = {
            "type": "choice", "choice": self.effort, "confidence": self.effort_confidence,
            "probabilities": self.effort_probabilities,
        }
        return probability(answer, level) or 0.0

    @property
    def think_more(self) -> bool:
        """Answer now at light, then think more (§3.6): a light turn where now_then_more and deep together reach
        THINK_MORE_MIN. `[dispatch] think_more` still decides whether the second look runs."""
        return (
            self.effort_level == "light"
            and self._effort_chance("now_then_more") + self._effort_chance("deep") >= THINK_MORE_MIN
        )

    @property
    def effort_level(self) -> str | None:
        """The level Jev's answer earns: off at EFFORT_OFF_MIN, deep at EFFORT_DEEP_MIN, light for any other answer (the
        quick answer of now_then_more included), and None when there is no answer (dom.effort then runs the turn at
        light by default)."""
        if self.effort is None:
            return None
        if self._effort_chance("off") >= EFFORT_OFF_MIN:
            return "off"
        if self._effort_chance("deep") >= EFFORT_DEEP_MIN:
            return "deep"
        return "light"

    @property
    def ready(self) -> bool:
        return self.done == "yes" and _confident(self.done_confidence)

    @property
    def owner_call(self) -> ForOwner | None:
        """Jev's answer to `for_owner` when confident (at FOR_OWNER_MIN) or `urgent`, else None: no answer is no
        decision."""
        if self.for_owner == "urgent":
            return "urgent"
        return self.confident_owner_call

    @property
    def confident_owner_call(self) -> ForOwner | None:
        """Jev's answer to `for_owner` only when confident (at FOR_OWNER_MIN), `urgent` too: what may ping the owner past
        his own words about pings, which an unsure "urgent" never does."""
        return self.for_owner if _confident(self.for_owner_confidence, FOR_OWNER_MIN) else None


def for_owner_question(owner: str, lessons: Sequence[str] = ()) -> dict:
    """The `for_owner` question, naming the owner as the chat knows him (his names and handle). His own messages in
    the window carry owner="true". `lessons` are what the owner told Dom about pings from here, in his words: one
    that covers the newest messages makes it `no`."""
    taught = "".join(
        f" The owner told Dom: \"{' '.join(lesson.split())[:300]}\". If that covers what is asked, answer no."
        for lesson in lessons[:5]
    )
    return {
        "type": "choice",
        "instructions": (
            f"Dom's owner goes by {owner}. Is anyone in the newest messages trying to reach the owner, asking Dom to "
            "check with him or pass something on to him, or waiting on an answer only he can give? Talking about him, "
            "or replying to him in a conversation he is in, is not that."
            + taught
        ),
        "criteria": _FOR_OWNER_CRITERIA,
    }


def _for_owner(answers: dict) -> tuple[ForOwner | None, float | None]:
    answer = answers.get("for_owner") or {}
    choice = answer.get("choice")
    return (choice if choice in _FOR_OWNER_CRITERIA else None), _confidence(answer)


def _confidence(answer: dict) -> float | None:
    value = answer.get("confidence")
    return value if type(value) in (int, float) and 0 <= value <= 1 else None


def _confident(value: float | None, threshold: float = 0.70) -> bool:
    return value is not None and value >= threshold


def persona_card(home: Home) -> str:
    _, body = home.scoped(allow_private=False).soul()
    return card_from_soul(body)


def card_from_soul(body: str) -> str:
    """The persona card Jev sees: the public SOUL.md's first section, at most 600 characters."""
    first = re.search(r"^##\s", body, re.MULTILINE)
    if first:
        following = re.search(r"^#{1,2}\s", body[first.end():], re.MULTILINE)
        if following:
            body = body[:first.end() + following.start()]
    return body.strip()[:600]


def chat_state(card: str, window_xml: str, room_state: str = "") -> str:
    """Jev's state: the persona card, the recent messages and, in a group, one line on how much of the talking Dom does
    and how lively the room is (room style §4.2)."""
    state = f"Dom's persona:\n{card}\n\nRecent messages:\n{window_xml}"
    return f"{state}\n\nThis group: {room_state}" if room_state else state


async def triage_online(
    jev: JevClient,
    card: str,
    window_xml: str,
    *,
    owner_dm: bool = False,
    group: bool = False,
    skills: Sequence[tuple[str, str]] = (),
    min_confidence: float = DEFAULT_ACTION_CONFIDENCE,
    owner: str | None = None,
    lessons: Sequence[str] = (),
    room_state: str = "",
    think_more: bool = False,
) -> Triage:
    """`skills` are (name, description) of the approved skills. When there are any, the same call also picks the one
    that fits, or none: no extra Jev call, and the choice is only ever a name from that list. With `owner` (his names,
    in a group or a friend's DM) the same call also asks whether someone is trying to reach him. With `think_more` the
    effort question offers now_then_more too (§3.6)."""
    questions = {
        "action": {
            "type": "choice",
            "instructions": _GROUP_ACTION_INSTRUCTIONS if group else "What should Dom do with the newest messages?",
            "criteria": _GROUP_ACTION_CRITERIA if group else _ACTION_CRITERIA,
        },
        "emoji": {
            "type": "choice",
            "instructions": "Which emoji best fits a reaction to the newest message?",
            "criteria": _EMOJI_CRITERIA,
        },
        "done": {
            "type": "choice",
            "instructions": "Is the sender done with this thought? Judge from the messages alone.",
            "criteria": _DONE_CRITERIA,
        },
    }
    effort_criteria = _THINK_MORE_CRITERIA if think_more else _EFFORT_CRITERIA
    questions["effort"] = {
        "type": "choice",
        "instructions": "How much should Dom think before he answers the newest messages?",
        "criteria": effort_criteria,
    }
    if owner_dm:
        questions["long"] = {"type": "choice", "instructions": "Will this take a while?", "criteria": _LONG_CRITERIA}
    offered = dict(skills[:SKILL_CHOICES])
    if offered:
        questions["skill"] = {
            "type": "choice",
            "instructions": (
                "Which approved procedure, if any, does Dom need to answer the newest messages well? "
                "Pick one only when it clearly applies to what is being asked."
            ),
            "criteria": {**offered, NO_SKILL: "No procedure is needed; Dom can just answer."},
        }
    if owner:
        questions["for_owner"] = for_owner_question(owner, lessons)
    answers = await jev.decide(chat_state(card, window_xml, room_state), questions)
    for_owner, for_owner_confidence = _for_owner(answers)
    skill_answer = answers.get("skill") or {}
    skill = skill_answer.get("choice")
    action_answer = answers.get("action") or {}
    emoji_answer = answers.get("emoji") or {}
    action = action_answer.get("choice")
    emoji = emoji_answer.get("choice")
    done_answer = answers.get("done") or {}
    long_answer = answers.get("long") or {}
    done = done_answer.get("choice")
    confidence = _confidence(action_answer)
    confident = _confident(confidence, min_confidence)
    if action == "ignore":
        confident = confident and _confident(
            probability(action_answer, "ignore"), OWNER_DM_IGNORE_MIN if owner_dm else IGNORE_MIN,
        )
    effort_answer = answers.get("effort") or {}
    effort = effort_answer.get("choice")
    effort = effort if effort in effort_criteria else None
    return Triage(
        action if action in tuple(_ACTION_CRITERIA) else None,
        emoji if emoji in tuple(_EMOJI_CRITERIA) else None,
        None,
        confident, confidence,
        done if done in tuple(_DONE_CRITERIA) else None, _confidence(done_answer),
        long_answer.get("choice") == "yes" and _confident(_confidence(long_answer)),
        skill if isinstance(skill, str) and skill in offered and _confident(_confidence(skill_answer)) else None,
        for_owner, for_owner_confidence,
        effort, _confidence(effort_answer),
        {level: chance for level in effort_criteria if (chance := probability(effort_answer, level)) is not None}
        if effort is not None else None,
    )


async def triage_follow_up(
    jev: JevClient, card: str, window_xml: str, follow_up: Sequence[str], room_state: str = "",
) -> float | None:
    """The group gate on a think-more follow-up (§3.6): Jev's confidence that `follow_up` (its bubbles) adds something
    to what Dom just said, or None when Jev says it doesn't, is unsure (below FOLLOW_UP_MIN) or gives no answer."""
    said = "\n".join(f"<bubble>{escape(text)}</bubble>" for text in follow_up)
    state = f"{chat_state(card, window_xml, room_state)}\n\nDom thought his last answer over and would add:\n{said}"
    answers = await jev.decide(state, {"follow_up": {
        "type": "choice",
        "instructions": "Should Dom send this follow-up to the group?",
        "criteria": _FOLLOW_UP_CRITERIA,
    }})
    answer = answers.get("follow_up") or {}
    confidence = _confidence(answer)
    return confidence if answer.get("choice") == "adds" and _confident(confidence, FOLLOW_UP_MIN) else None


async def triage_offline(
    jev: JevClient, card: str, window_xml: str, *, owner: str | None = None, lessons: Sequence[str] = (),
) -> Triage:
    questions: dict[str, dict] = {
        "kapoh": {
            "type": "score",
            "instructions": "How much would Dom want to interrupt his offline time to join in?",
            "criteria": ["boring", "mildly interesting", "juicy", "must jump in now"],
        },
    }
    if owner:
        questions["for_owner"] = for_owner_question(owner, lessons)
    answers = await jev.decide(chat_state(card, window_xml), questions)
    score = (answers.get("kapoh") or {}).get("score")
    for_owner, for_owner_confidence = _for_owner(answers)
    return Triage(
        None, None, score if type(score) in (int, float) and 0 <= score <= 3 else None, False,
        for_owner=for_owner, for_owner_confidence=for_owner_confidence,
    )


async def triage_for_owner(
    jev: JevClient, card: str, window_xml: str, owner: str, lessons: Sequence[str] = (),
) -> Triage:
    """`for_owner` alone: while Dom is asleep in a chat no other triage runs, so this small call asks only that."""
    answers = await jev.decide(chat_state(card, window_xml), {"for_owner": for_owner_question(owner, lessons)})
    for_owner, for_owner_confidence = _for_owner(answers)
    return Triage(None, None, None, False, for_owner=for_owner, for_owner_confidence=for_owner_confidence)


SAME_ASK_CRITERIA = {
    "same": (
        "The newer messages ask the same thing again, nudge about it, rephrase it, or follow up on the earlier ask. "
        "Chat that wants nothing new from the owner is this too."
    ),
    "new": "The newer messages ask the owner for something different from the earlier ask.",
}


def _msgs_xml(messages: Sequence[dict]) -> str:
    return "\n".join(f"<msg from={quoteattr(m['sender_name'] or 'someone')}>{escape(m['text'] or '')}</msg>" for m in messages)


async def triage_new_ask(jev: JevClient, earlier: Sequence[dict], newer: Sequence[dict]) -> bool:
    """Whether the owner, already told of an ask (`earlier`, the asking messages), is being asked something genuinely
    new by the messages since (`newer`). Only a confident `new` is yes: an unsure answer leaves it the same ask."""
    state = f"The owner was already told about this ask:\n{_msgs_xml(earlier)}\n\nMessages since:\n{_msgs_xml(newer)}"
    answers = await jev.decide(state, {"same_ask": {
        "type": "choice",
        "instructions": "Is anyone in the messages since asking the owner something different from the earlier ask?",
        "criteria": SAME_ASK_CRITERIA,
    }})
    answer = answers.get("same_ask") or {}
    return answer.get("choice") == "new" and _confident(_confidence(answer))


async def triage_urgency(jev: JevClient, card: str, window_xml: str) -> float | None:
    answers = await jev.decide(chat_state(card, window_xml), {
        "urgency": {
            "type": "score",
            "instructions": "How urgently do the owner's newest messages need Dom to respond?",
            "criteria": [
                "casual chat, can wait",
                "would like an answer soon",
                "needs Dom now: a task, a deadline, a problem",
                "emergency",
            ],
        },
    })
    answer = answers.get("urgency") or {}
    score = answer.get("score")
    return score if answer.get("type") == "score" and type(score) in (int, float) and 0 <= score <= 3 else None


async def triage_stay(jev: JevClient, card: str, window_xml: str) -> int:
    """Minutes (0, 10 or 30) Dom would stay online after this reply, judged from the conversation as it stands.
    Anything short of a confident answer is 0: the session then ends as it was going to."""
    answers = await jev.decide(chat_state(card, window_xml), {
        "stay": {
            "type": "choice",
            "instructions": "Dom has just replied. Would he want to stay in this conversation a while longer?",
            "criteria": _STAY_CRITERIA,
        },
    })
    answer = answers.get("stay") or {}
    choice = answer.get("choice")
    return STAY_MINUTES.get(choice, 0) if isinstance(choice, str) and _confident(_confidence(answer)) else 0
