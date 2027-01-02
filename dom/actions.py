"""The final result of a turn: what Dom does in the chat."""

from __future__ import annotations

import re

from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from dom.notes import (
    CALENDAR_DATE_PATTERN, CALENDAR_DAY_PATTERN, CLOCK_HOUR_PATTERN, CLOCK_TIME_PATTERN, RELATIVE_TIME_PATTERN,
)
from dom.style import scrub_dashes

if TYPE_CHECKING:
    from dom.telegram.format import TextChunk

# The emoji Telegram accepts as a bot reaction (Bot API, ReactionTypeEmoji). A test keeps this in
# step with the list in aiogram's documentation of that type.
REACTIONS = (
    "❤", "👍", "👎", "🔥", "🥰", "👏", "😁", "🤔", "🤯", "😱", "🤬", "😢", "🎉", "🤩", "🤮", "💩", "🙏", "👌",
    "🕊", "🤡", "🥱", "🥴", "😍", "🐳", "❤‍🔥", "🌚", "🌭", "💯", "🤣", "⚡", "🍌", "🏆", "💔", "🤨", "😐", "🍓",
    "🍾", "💋", "🖕", "😈", "😴", "😭", "🤓", "👻", "👨‍💻", "👀", "🎃", "🙈", "😇", "😨", "🤝", "✍", "🤗", "🫡",
    "🎅", "🎄", "☃", "💅", "🤪", "🗿", "🆒", "💘", "🙉", "🦄", "😘", "💊", "🙊", "😎", "👾", "🤷‍♂", "🤷", "🤷‍♀",
    "😡",
)
SEEN = "👀"


TELEGRAM_TEXT_LIMIT = 4096


def utf16_len(text: str) -> int:
    """Length in UTF-16 code units, as Telegram counts message length."""
    return len(text.encode("utf-16-le")) // 2


class Bubble(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)
    reply_to: int | None = None
    delete_after: float | None = Field(default=None, ge=1, le=30)

    # An in-memory continuation after Telegram migrates a group mid-reply.
    _telegram_chunk: TextChunk | None = PrivateAttr(default=None)


# Video renders slowly (about 10 s per second of speech for an everyday note, about 36 s for a special one), so its
# text is capped to what finishes inside the studio's deadlines (180 s and 420 s). The studio enforces the same caps.
VIDEO_TEXT_MAX = 200
SPECIAL_TEXT_MAX = 120
SCENE_MAX = 200


PLACE_KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")  # a note name under memory/places/


class VideoNote(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=VIDEO_TEXT_MAX, strict=True)
    special: bool = Field(default=False, strict=True)
    scene: str = Field(default="", max_length=SCENE_MAX, strict=True)  # where Dom is; the note is filmed there
    place: str = Field(default="", strict=True)  # the key of a known place the scene is set in (dom/place_photos.py)

    @field_validator("place", mode="before")
    @classmethod
    def _a_key_or_nothing(cls, value: object) -> object:
        return value if isinstance(value, str) and PLACE_KEY.fullmatch(value) else ""

    @model_validator(mode="after")
    def _special_is_shorter(self) -> VideoNote:
        if self.special and len(self.text) > SPECIAL_TEXT_MAX:
            raise ValueError(f"a special video note's text is at most {SPECIAL_TEXT_MAX} characters")
        return self


MAX_BUBBLES = 4
# How Dom's own media and Telegram media read in the chat window: a "[kind]" label on his sent media and a
# <media kind=...> tag on any message with media.
_FAKE_MEDIA = re.compile(
    r"<media\s+kind=|</media>|^\s*\[(?:photo|image|picture|voice|voice note|video|video note|video_note|special|"
    r"sticker|gif|animation|audio|document)\](?!\()",
    re.IGNORECASE | re.MULTILINE)


_MEDIA_LABEL = re.compile(
    r"\s*\[(photo|image|picture|voice|voice note|video|video note|video_note)\](?!\()\s*", re.IGNORECASE)
_MEDIA_TAG = re.compile(r"<media\b[^>]*>.*?</media>|<media\b[^>]*/?>", re.IGNORECASE | re.DOTALL)


def fake_media(text: str) -> bool:
    """Whether a bubble's text imitates a media message instead of being something to say."""
    return bool(_FAKE_MEDIA.search(text))


# A bubble that promises media ("sending you a pic", "here's a voice note", "let me take a selfie") when the media
# field is empty. A deterministic list, English with a little Singlish ("send u pic"), kept narrow on purpose: a missed
# promise costs one unkept sentence, a wrong hit costs a model call and a changed reply. Only a direct promise to the
# reader counts: a first-person present or near future statement whose object is the media itself, with the reader
# ("you", "u") or nobody as its recipient. Never a question, a negation, a deferral, a link, a third party ("to her"),
# "take a look", or words in quotes or reported speech.
_MEDIA_NOUN = {
    "image": r"selfies?|pics?|pix|pictures?|photos?|images?",
    "voice": r"voice\s*(?:notes?|messages?|msgs?|memos?|clips?)|vns?|audio\s+(?:notes?|messages?)",
    "video_note": r"(?:video|vid)\s*(?:notes?|messages?|msgs?|clips?)|videos?|vids?",
    "sticker": r"stickers?",
    "gif": r"gifs?",
}
STUDIO_FIELDS = ("image", "voice", "video_note")
MEDIA_FIELDS = (*STUDIO_FIELDS, "sticker", "gif")
_NOUN = "|".join(f"(?P<{kind}>{pattern})" for kind, pattern in _MEDIA_NOUN.items())
_MODIFIER = r"(?:(?:a|an|one|the|my|your|another|some|quick|little|new|cute|nice|fresh|short|funny)\s+){0,3}"
_OBJECT = rf"(?:(?:you|u|ya|over)\s+)?{_MODIFIER}(?:{_NOUN})\b"
_LEAD = r"(?:ok|okay|omg|so|and|now|wait|hold\s+on|ya|yeah|lol|haha|aight|alright)"
_PROMISE = re.compile(
    rf"(?:"
    # "I'll send / let me take / I'm gonna record ... a pic"
    rf"\b(?:i'll|ill|i\s+will|i'm\s+going\s+to|i\s+am\s+going\s+to|i'm\s+gonna|im\s+gonna|gonna|imma|i'ma|let\s+me|lemme)\s+"
    rf"(?:just\s+|quickly\s+|go\s+(?:and\s+)?)?(?:send|snap|take|record|shoot|share|show|make|grab)\s+"
    # "I'm sending a pic", "i am taking a selfie"
    rf"|\b(?:i'm|im|i\s+am)\s+(?:just\s+)?(?:sending|snapping|taking|recording|attaching)\s+"
    # "ok sending you a pic", "sending a pic now": the bare form only opens a sentence
    rf"|^[\s,]*(?:{_LEAD}[\s,!]+)*sending\s+"
    # "send u pic"
    rf"|\b(?:send|snap)\s+(?:u|you|ya)\s+"
    # "here's a selfie", "here is the pic"
    rf"|\bhere(?:'s|\s+is|\s+are)\s+"
    rf"){_OBJECT}",
    re.IGNORECASE,
)
_NOT_A_PROMISE = re.compile(
    r"n't\b|\b(?:not|never|cannot|cant|wont|if|unless|maybe|someday|tomorrow|tonight|later|next\s+time|once|"
    r"did|do|does|can|could|would|will|should|have|has|are|is|was|were|why|what|how|when|where|who|"
    r"said|says|told|asked|wrote|texted|replied|quoted|goes|look)\b|https?://",
    re.IGNORECASE,
)
# Whoever else the media is for: "a pic to her", "a selfie for Sam".
_THIRD_PARTY = re.compile(r"\b(?:to|for)\s+(?:(?i:him|her|them|us|his|everyone|everybody|someone|my\s+\w+)\b|[A-Z][a-z]+)")
_QUOTED = re.compile(r'"[^"]*"|\u201c[^\u201d]*\u201d')
# A bare hand-over ("here you go", "there ya go", "here it is"): it hands over whatever was asked for.
_HANDOVER = re.compile(
    rf"^[\s,]*(?:{_LEAD}[\s,!.]+)*(?:(?:here|there)\s+(?:you|ya|u)\s+go|here\s+it\s+is"
    r"|here(?:'s|\s+is)\s+(?:one|it|another(?:\s+one)?)|ta-?da|voila)\b",
    re.IGNORECASE,
)
_SENTENCE = re.compile(r"[^.!?\n]+[.!?]*\s*")


def _promises_in(sentence: str) -> set[str]:
    if sentence.rstrip().endswith("?"):
        return set()
    # "here is/are" and "I will/am" are the promise itself; any other question word, negation or deferral rules it out.
    scrubbed = re.sub(r"\b(?:here\s+(?:is|are)|i\s+will|i\s+am\s+going\s+to|i\s+am)\b", "", sentence, flags=re.IGNORECASE)
    if _NOT_A_PROMISE.search(scrubbed):
        return set()
    kinds: set[str] = set()
    for match in _PROMISE.finditer(sentence):
        if not _THIRD_PARTY.search(sentence, match.end()):
            kinds.update(kind for kind in _MEDIA_NOUN if match.group(kind))
    return kinds


def promising_sentences(text: str, handover: frozenset[str] = frozenset()) -> list[tuple[int, int, set[str]]]:
    """The sentences of `text` that promise media, as (start, end, fields). Quoted words are not looked at. A bare
    hand-over sentence ("here you go") promises the fields in `handover`."""
    masked = _QUOTED.sub(lambda quoted: " " * len(quoted.group()), text.replace("\u2019", "'"))  # same length: same offsets
    found = (
        (sentence.start(), sentence.end(), _promises_in(sentence.group()) | (
            set(handover) if handover and not sentence.group().rstrip().endswith("?")
            and _HANDOVER.match(sentence.group()) else set()))
        for sentence in _SENTENCE.finditer(masked)
    )
    return [item for item in found if item[2]]


def promised_media(text: str, handover: frozenset[str] = frozenset()) -> set[str]:
    """The media fields ("image", "voice", "video_note", "sticker", "gif") a bubble's text promises to send."""
    return set().union(*(kinds for _, _, kinds in promising_sentences(text, handover)))


# A message that asks Dom for media: a verb of sending or seeing before a media noun ("send me a pic", "can i see your
# outfit", "lemme hear your voice"), or a media noun asked for on its own ("selfie?", "voice note pls"). Used to tell
# media someone asked for from media Dom sent on his own; a miss only files an item under "unprompted".
_ANY_MEDIA = "|".join(_MEDIA_NOUN[field] for field in STUDIO_FIELDS)


def _asks_for(nouns: str, objects: str = "") -> re.Pattern[str]:
    return re.compile(
        r"\b(?:send|show|take|snap|record|share|post|gimme|give\s+(?:me|us)|(?:can|could|may)\s+(?:i|we)\s+(?:see|hear|get|have)"
        r"|let\s+(?:me|us)\s+(?:see|hear)|lemme\s+(?:see|hear)|wanna\s+(?:see|hear)|want\s+to\s+(?:see|hear))\b"
        rf"[^.!?\n]{{0,40}}?(?:\b(?:{nouns})\b{objects})"
        rf"|(?:^|[.!?\n]\s*)(?:(?:a|another|one(?:\s+more)?|some)\s+)?(?:{nouns})\s*(?:pls|plz|please)?\s*[?!]*\s*$",
        re.IGNORECASE | re.MULTILINE,
    )


_ASKS_FOR_MEDIA = _asks_for(_ANY_MEDIA, r"|\b(?:your|ur)\s+(?:face|voice|outfit|fit)\b|\b(?:yourself|urself)\b")
def _asks_for_one(nouns: str) -> re.Pattern[str]:
    """`_asks_for`, and a request named by what it shows (R4-3: "a fish sticker this time", "now a penguin sticker
    pls", "got a pizza sticker?", "another one, a dog sticker this time"): a clause that ends on the noun, led by an
    article or "another" and up to two words. A remark ("that sticker was ugly lol") is none."""
    return re.compile(
        _asks_for(nouns).pattern
        + r"|(?:^|[.!?\n,]\s*)(?:(?:ok(?:ay)?|now|and|so|then|got|have|(?:do\s+)?(?:u|you)\s+(?:got|have))\s+)*"
        rf"(?:a|an|another|one(?:\s+more)?|some|any)\s+(?:[^\s.!?,]+\s+){{0,2}}?(?:{nouns})"
        r"\s*(?:(?:this\s+time|now|too|again|instead|then)\s*)?(?:pls|plz|please)?\s*[?!]*\s*$",
        re.IGNORECASE | re.MULTILINE,
    )


_ASKS_FOR_STICKER = _asks_for_one(r"stickers?")
_ASKS_FOR_GIF = _asks_for_one(r"gifs?")
# A request turned down in its own clause: "don't send me a pic", "no need to show your outfit".
_NEGATED_ASK = re.compile(r"\b(?:don'?t|do\s+not|never|no\s+need\s+to|not|without|stop|quit)\b[^.!?\n,;]*$", re.I)


def _asks(pattern: re.Pattern[str], text: str) -> bool:
    text = text.replace("’", "'")
    return any(not _NEGATED_ASK.search(text[:match.start()]) for match in pattern.finditer(text))


def asks_for_media(text: str) -> bool:
    """Whether a message asks Dom for a photo, a voice note or a video, and not in a negated clause."""
    return _asks(_ASKS_FOR_MEDIA, text)


def asks_for_sticker(text: str) -> bool:
    """Whether a message asks Dom for a sticker ("send another sticker", "sticker pls"), not "don't send stickers"."""
    return _asks(_ASKS_FOR_STICKER, text)


def asked_media(text: str) -> frozenset[str]:
    """The fields of what a message asks Dom to send that only those fields can carry: a sticker, a GIF. A bare "here you
    go" in a reply with no media then promises it (`Actions.unkept_media_promises`)."""
    return frozenset(
        field for field, pattern in (("sticker", _ASKS_FOR_STICKER), ("gif", _ASKS_FOR_GIF)) if _asks(pattern, text)
    )


# A bubble that says Dom is about to do something with a tool ("i'll add it", "let me check", "on it") on a turn that
# called none. The final answer is the last thing a turn runs, so such a bubble is an empty promise. A deterministic
# list kept narrow on purpose: a missed promise costs one unkept sentence, a wrong hit costs a model call. It needs a
# first-person lead and a verb a tool does, and never fires on a question, a negation, a deferral, quoted or reported words.
_ACTION_VERB = (
    r"(?:check(?!\s+(?:in|back|on\s+(?:you|u|it\s+later))\b)|look\s+(?:it\s+|that\s+|this\s+)?up|look\s+(?:at|into|through)|"
    r"search|google|find|add|create|schedule|book|set|fire|put|delete|remove|cancel|save|update|pull\s+up|open|run|"
    r"note|remind|write|log|record\s+it|fix|re-?add|redo|try\s+(?:adding|creating|setting|again))"
)
_FIRST_PERSON = r"(?:i'll|ill|i\s+will|i'm\s+going\s+to|i\s+am\s+going\s+to|i'm\s+gonna|im\s+gonna|gonna|imma|i'ma|let\s+me|lemme)"
_ACTION_PROMISE = re.compile(
    rf"\b{_FIRST_PERSON}\s+"
    rf"(?:just\s+|quickly\s+|go\s+(?:and\s+)?|now\s+|also\s+)?{_ACTION_VERB}\b"
    # "on it" only as the whole of what is said (not "on it like a car bonnet"), "doing it now", and "adding it now"
    rf"|^[\s,]*(?:(?:ok|okay|yep|yeah|sure|aight|alright|fine|k)[\s,!.]+)*(?:on\s+it(?=[\s,]*(?:[^\w\s]|$))|doing\s+(?:it|that|this)\s+now\b)"
    r"|^[\s,]*(?:(?:ok|okay|yep|yeah|sure|aight|alright|fine|k)[\s,!.]+)*(?:adding|creating|setting|booking|scheduling|deleting|"
    r"removing|cancell?ing|saving|updating|checking|searching|firing|putting|looking\s+(?:it\s+|that\s+)?up)\b[^.?!]{0,40}?"
    r"\b(?:now|rn|right\s+now)\b",
    re.IGNORECASE,
)
# A time that says what the thing is for ("a reminder for tomorrow", "add it for monday") is not a deferral of the doing.
# Only "for": "on monday" or "by friday" may as well say when Dom will do it ("i'll find out on monday").
_FOR_A_TIME = re.compile(
    r"\bfor\s+(?:the\s+)?(?:tomorrow|tonight|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"weekend|next\s+\w+|later\s+today)\b",
    re.IGNORECASE,
)
# "the second / the minute <clause>" is a time when what follows is a clause with its own subject, whoever that is: "the
# second you send it", "the minute mia gets back", "the second it's done". A pronoun takes any verb but a past one ("the
# second you sent" is the second thing you sent, a noun); another subject needs a present verb ("the task finishes").
_PAST = r"(?:\w+ed|sent|gave|made|took|got|found|wrote|showed|brought|left|did|said|told|drew|bought|sang|read)"
_PRONOUN = r"(?:i|i'm|im|you|you're|youre|u|we|we're|they|they're|he|he's|she|she's|it|it's|its|that|that's|this)"
_TIME_CLAUSE = (
    rf"(?:the\s+(?:second|minute)|as\s+soon\s+as)\s+"
    rf"(?:{_PRONOUN}\s+(?!{_PAST}\b)\w+|(?:the\s+|that\s+|this\s+|my\s+|your\s+)?\w+\s+(?!(?:was|has)\b)\w+(?:s|es)\b)"
)
_NOT_AN_ACTION = re.compile(
    r"n't\b|\b(?:not|never|no|cannot|cant|wont|if|unless|maybe|perhaps|probably|someday|eventually|tomorrow|tonight|later|"
    r"next|once|after|before\s+you|when|whenever|until|till|while|because|so\s+that|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|weekend|in\s+the\s+(?:morning|evening)|"
    r"sometime|some\s+time|soon|one\s+day|at\s+some\s+point|"
    # waiting on something else to happen first: "i'll add it the moment that task finishes", "i'll add it the second you
    # send it"; a leading "the second ..." is handled in promised_action, and "the second you sent" is a noun
    r"the\s+moment|the\s+instant|" + _TIME_CLAUSE + r"|"
    r"said|says|told|asked|wrote|texted|replied|quoted|goes|want|wanna|should|would|could|can|did|does)\b|https?://",
    re.IGNORECASE,
)
# A condition addressed to the reader ("say the word", "lmk", "tell me which one"): the offer waits for their word, so
# nothing is due now. Only a clause that says this counts; a bare "ask" or "say" elsewhere ("i'll ask mia") is no condition.
_ON_YOUR_WORD = re.compile(
    r"\b(?:say|tell\s+me|text\s+me|ping\s+me|nudge\s+me|ask(?:\s+me)?|lmk|give\s+me\s+the\s+(?:word|go|nod))\b",
    re.IGNORECASE,
)
_FIRST_PERSON_CLAUSE = re.compile(rf"\b{_FIRST_PERSON}\b", re.IGNORECASE)
_AHEAD_OF_THE_PROMISE = re.compile(r"\bthe\s+(?:second|minute)\b", re.IGNORECASE)  # "the second i'm home i'll ...": a time
_CLAUSE_BREAK = re.compile(r"\s*[,;:\u2014\u2013]\s*|\s+-+\s+|\s+(?:and|then|but)\s+", re.IGNORECASE)
ACTION_QUOTE_MAX = 160


def _waits(words: str, promise: re.Match[str]) -> bool:
    """Whether one promise in a sentence is not due now: its own clause defers it, or a clause before it that makes no
    promise of its own says what it waits for. Each promise is judged alone, so "i'll ask mia tomorrow and i'll check the
    calendar now" still promises the second half."""
    breaks = list(_CLAUSE_BREAK.finditer(words))
    start = max((b.end() for b in breaks if b.end() <= promise.start()), default=0)
    end = min((b.start() for b in breaks if b.start() >= promise.end()), default=len(words))
    own = _FOR_A_TIME.sub(" ", words[start:end])  # what the thing is for, taken out before looking for a deferral
    if _NOT_AN_ACTION.search(own) or _AHEAD_OF_THE_PROMISE.search(words[start:promise.start()]):
        return True
    before, begin = [], 0
    for b in breaks:
        if b.end() > start:
            break
        before.append((words[begin:b.start()], b.group().strip().lower()))
        begin = b.end()
    return any(
        not _FIRST_PERSON_CLAUSE.search(clause)
        and (
            _NOT_AN_ACTION.search(clause) or _AHEAD_OF_THE_PROMISE.search(clause)
            # "say the word and i'll ...", but not the idiom "say less, i'll ..."
            or (joiner in ("and", "then") and _ON_YOUR_WORD.search(clause))
        )
        for clause, joiner in before
    )


def promised_action(text: str) -> str | None:
    """The first sentence of a bubble that promises Dom is about to do something now, as written, else None. Quoted
    words and questions are not looked at; a negation, a deferral or reported speech rules a promise out."""
    masked = _QUOTED.sub(lambda quoted: " " * len(quoted.group()), text.replace("\u2019", "'"))
    for sentence in _SENTENCE.finditer(masked):
        words = sentence.group()
        if words.rstrip().endswith("?"):
            continue
        if any(not _waits(words, promise) for promise in _ACTION_PROMISE.finditer(words)):
            return text[sentence.start():sentence.end()].strip()[:ACTION_QUOTE_MAX]
    return None


# What the reader is told to do: a clause that opens by telling them.
_TOLD_TO = re.compile(
    r"^\W*(?:(?:pls|please|just|and|then|first|next|ok|okay|so|now|you\s+(?:can|need\s+to|have\s+to|should|just))\b[\s,]*)*"
    # as a noun it reports something done: "reply sent to mia", "restart done"
    r"(?!(?:reply|restart|copy|install|scan)(?:'s|\s+(?:is|was|sent|done|saved|finished|completed?|queued|drafted|logged))\b)"
    r"(?:run|type|paste|send|open|tap|press|click|copy|enter|reply|restart|install|scan|forward|share|pick|choose|log\s+in|"
    r"sign\s+in|go\s+to)\b(?!\s+(?:it\s+|that\s+)?(?:to\s+)?(?:you|u|ya)\b)",
    re.IGNORECASE,
)
# Plainly asked of the reader. After a promise a bare verb is Dom's next step ("i'll fix it, restart it, and ...").
_ASKED_OF_READER = re.compile(
    r"^(?!.*\b(?:for|to)\s+(?:you|u|ya)\b)"
    r"(?:\W*(?:(?:and|then|ok|okay|so|now|first|next)\b[\s,]*)*(?:pls|please|just|you)\b|.*\bme\b|.*\bplease\W*$)",
    re.IGNORECASE,
)
# A condition on an instruction ("if it asks, tap allow"), unless it speaks of Dom.
_CONDITION_ON_IT = re.compile(
    r"^(?!.*\b(?:i|i'\w+|im|ill|we)\b)\W*(?:(?:and|then|but|ok|okay|so)\b[\s,]*)*(?:if|when|once|after|before|until)\b",
    re.IGNORECASE,
)


def without_promise(sentence: str) -> str:
    """Only what `sentence` tells the reader to do, with any condition on it ("run <command> there and send me the code
    and i'll run it" loses the last clause), or "" when it tells them nothing. Everything else goes, whatever it says:
    it may be a promise no pattern knows, or a claim. The caller still checks what is left."""
    masked = re.sub(r"`[^`\n]*`", lambda code: "_" * len(code[0]), sentence.replace("\u2019", "'"))  # never split code
    breaks = list(_CLAUSE_BREAK.finditer(masked))
    starts, ends = [0, *(b.end() for b in breaks)], [*(b.start() for b in breaks), len(sentence)]
    clauses = [masked[start:end] for start, end in zip(starts, ends)]
    promises = [any(p.search(c) for p in (_FIRST_PERSON_CLAUSE, _ACTION_PROMISE, _LATER_LEAD)) for c in clauses]
    kept, promised = set(), False
    for index, clause in enumerate(clauses):
        if promises[index]:
            promised = True
        elif _TOLD_TO.match(clause) and (not promised or _ASKED_OF_READER.match(clause)):
            kept.add(index)
            promised = False
    if not kept:
        return ""
    last = len(clauses) - 1
    kept |= {
        index for index, clause in enumerate(clauses)
        if not promises[index] and _CONDITION_ON_IT.match(clause)
        and (index + 1 in kept or (index == last and index - 1 in kept))
    }
    runs: list[list[int]] = []  # [first, last] clause of each stretch kept, so each stays as written
    for index in sorted(kept):
        if runs and runs[-1][1] == index - 1:
            runs[-1][1] = index
        else:
            runs.append([index, index])
    words = ", ".join(sentence[starts[first]:ends[end]].strip() for first, end in runs).rstrip(" .!,;:")
    stop = sentence.rstrip()[-1]
    return words + (stop if stop in ".!" else "")


# A commitment about later: after this reply Dom will reach the owner, bring news back, watch or chase something, or
# tell someone else. `promised_action` leaves these out, since a deferral is not something due now, but nothing runs
# after a reply, so each needs a real mechanism behind it (turn_ledger.later_claim). What is read is a first person
# lead and then what Dom says he will do; offers, questions, negations, quoted words and anything that waits on the
# owner's next message ("send it over and i'll check") promise nothing that can't be kept.
_LATER_LEAD = re.compile(
    r"(?:\b(?:i'll|ill|i\s+will|i'm\s+going\s+to|im\s+going\s+to|i\s+am\s+going\s+to|i'm\s+gonna|im\s+gonna|imma|i'ma|"
    r"let\s+me|lemme)\s+|\b(?:i'm|im|i\s+am)\s+(?=(?:(?:still|also|now)\s+)?(?:keeping|watching|monitoring|chasing)\b)|"
    r"(?:^|[.!;,:\u2014])\s*(?:(?:ok(?:ay)?|yep|yeah|sure|and|also|will\s+do)[\s,!]+)*will\s+)"
    r"(?:(?:just|also|then|still|definitely|totally|def|quietly|now|be\s+sure\s+to|make\s+sure\s+to|remember\s+to|"
    r"try\s+(?:to|and)|go\s+and|be)\s+)*",
    re.IGNORECASE,
)
_YOU = r"(?:you|u|ya)\b"
# Whom a relay names. A name is read by its capital letter, whatever the pattern's flags.
_THEM = r"(him|her|them|the\s+owner|(?-i:[A-Z][a-z]+))\b"  # the only capturing group in a duty
# (kind, what follows the lead, whether only a later time or condition makes it a commitment about later)
_LATER_DUTIES = tuple((kind, re.compile(pattern, re.IGNORECASE), needs_mark) for kind, pattern, needs_mark in (
    ("ping", rf"(?:remind|nudge|ping|buzz|message|text|dm|alert|notify)\s+{_YOU}(?!\s+(?:that|of|how|what)\b)", False),
    ("ping", rf"(?:check(?:ing)?\s+(?:up\s+on|on|in\s+on|in\s+with|back\s+with)|follow(?:ing)?\s+up\s+with|"
             rf"circle\s+back\s+(?:to|with))\s+{_YOU}", False),
    ("report", rf"let\s+{_YOU}\s+know(?!\s*:|\s+(?:that|what\s+i\s+think)\b)|keep(?:ing)?\s+{_YOU}\s+"
               r"(?:posted|updated|in\s+the\s+loop)|report(?:ing)?\s+back(?!\s+to\s+(?!you\b|u\b))|"
               rf"get\s+back\s+to\s+{_YOU}", False),
    ("report", rf"(?:tell|update|fill|give)\s+{_YOU}(?!\s+(?:what|something|this)\s*[,:])", True),
    ("relay", rf"(?:tell|ask|message|text|dm|remind|ping|nudge|notify|email)\s+{_THEM}|let\s+(?!me\b){_THEM}\s+know\b|"
              rf"(?:check(?:ing)?\s+with|follow(?:ing)?\s+up\s+with|get\s+back\s+to|report\s+back\s+to)\s+{_THEM}|"
              r"pass(?:ing)?\s+(?:it|that|this|them|(?:your|the|his|her|their)\s+[\w'-]+)\s+(?:on|along)\b|"
              r"pass(?:ing)?\s+(?:on|along)\s+(?:your|the|that|this)\s+(?:message|note|answer|word|info|news|details?)\b|"
              r"pass(?:ing)?\s+(?:it|that|this|them|(?:your|the|his|her|their)\s+(?:answer|reply|message|note|news))\s+to\b|"
              r"forward(?:ing)?\s+(?:it|that|this|your\s+\w+)", False),
    ("ping", r"(?:check(?:ing)?\s+(?:in|back)(?!\s+(?:on|with)\b)|circle\s+back)\b", False),
    ("watch", r"(?:check(?:ing)?\s+(?:(?:in|back)\s+(?:on|with)|again\b|on\b|up\s+on)|follow(?:ing)?[\s-]+up\b|"
              r"chas(?:e|ing)\b|keep(?:ing)?\s+(?:a\s+(?:close\s+)?|an\s+)?(?:eye|watch|tabs|lookout)\b|"
              r"watch(?:ing)?\s+(?:out\s+)?for\b|watch(?:ing)?\s+(?:[\w'-]+\s+){1,3}?for\s+(?:you|u)\b|"
              r"look\s+out\s+for\b|monitor(?:ing)?\b)", False),
    # Not bare "watch": "i'll watch it tonight" is a film.
    ("watch", r"(?:check(?:ing)?|look(?:ing)?\s+(?:(?:it|that|this)\s+)?(?:up|into))\b", True),
))
# A further duty of the same lead: "i'll ask mei and let you know".
_ALSO = re.compile(r"(?:,\s*|\s+(?:and|then)\s+)(?:(?:then|also|will)\s+)*", re.IGNORECASE)
_LATER_MARK = re.compile(
    r"\b(?:later|tomorrow|tonight|soon|afterwards?|next\s+\w+|every\b|each\b|in\s+(?:a\s+(?:bit|while|few)|an?\s+hour|\d+)|"
    r"in\s+the\s+(?:morning|afternoon|evening)|(?:on\s+)?(?:mon|tues|wednes|thurs|fri|satur|sun)day|at\s+\d|by\s+then|"
    r"after\b|when\b|whenever\b|once\b|as\s+soon\s+as|the\s+(?:moment|second|minute)\b|if\b|until\b|"
    # "i'll tell you what she says": it waits on their answer
    r"what\s+(?!(?:i|you|u|it|that|this|the|we)\b)[\w'-]+(?:\s+and\s+[\w'-]+)?\s+(?:says?|picks?|taps?|chooses?)\b(?!\s*:)|(?:her|his|their)\s+(?:reply|answer)\b(?!\s*:))",
    re.IGNORECASE,
)
_TRIGGER = re.compile(
    r"\b(?:when(?:ever)?|once(?!\s+(?:a|per)\b)|as\s+soon\s+as|after|if|until|the\s+(?:moment|second|minute))\s+"
    r"(?P<event>[^,.;!?\n]*)", re.IGNORECASE,
)
# The event is the owner's own next message or choice, which a reply turn answers.
_ON_THEIR_MESSAGE = re.compile(
    r"^(?:you|u)(?:'d|\s+would)?\s+(?:send|tell|say|share|paste|forward|give|drop|message|text|reply|ask|let\s+me|decide|"
    r"want|like|need|wish|prefer|pick|choose|confirm|show|wanna)\b", re.IGNORECASE,
)
_AFTER_THEIR_WORD = re.compile(
    r"\b(?:say|tell\s+me|text\s+me|ping\s+me|message\s+me|nudge\s+me|send\s+(?:me|it|that|the)|share|paste|show\s+me|"
    r"give\s+me|drop\s+(?:me|it)|lmk|let\s+me\s+know|ask(?:\s+me)?)\b[^.!?;]*?(?:\band\b|\bthen\b|,)\s*$",
    re.IGNORECASE,
)
# Watching one's own self is talk, not a job: "i'll monitor my sass".
_OWN_SELF = re.compile(r"\s*(?:on\s+)?(?:my|myself)\b", re.I)
_NOT_PROMISED = re.compile(r"n't\b|\b(?:not|never|cannot|cant|wont|no\s+longer|only)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Later:
    """One thing a sentence says Dom will do after this reply."""

    kind: str  # "ping" (reach the owner), "report" (bring news back), "watch" (check or chase), "relay" (tell someone)
    trigger: str = ""  # the event it waits on ("they reply"), "" for a set time or none
    to: str = ""  # whom a relay names, as written


def later_commitments(sentence: str) -> tuple[Later, ...]:
    """What a sentence commits Dom to doing later (see the note above). Quoted words are not looked at."""
    text = _QUOTED.sub(lambda quoted: " " * len(quoted.group()), sentence.replace("\u2019", "'")).rstrip()
    found: list[Later] = []
    for lead in _LATER_LEAD.finditer(text):
        before = text[:lead.start()]
        if _AFTER_THEIR_WORD.search(before) or re.search(r"\b(?:said|says|wrote|texted|quoted|goes)[\s:,'\u2018]*$", before, re.I):
            continue
        starts = [lead.end(), *(join.end() for join in _ALSO.finditer(text, lead.end()))]
        for start in starts:
            duty = next(((kind, match, needs) for kind, pattern, needs in _LATER_DUTIES
                         if (match := pattern.match(text, start))), None)
            if duty is None:
                continue
            kind, match, needs_mark = duty
            # "let me check again" is done now, in this turn.
            immediate = lead.group().lower().startswith(("let me", "lemme")) and text[start:].lower().startswith("check")
            needs_mark = needs_mark or immediate
            clause = re.split(r"[,;]|\bbut\b", text[:match.end()])[-1]
            if kind == "watch" and _OWN_SELF.match(text, match.end()):
                continue
            if _NOT_PROMISED.search(clause) or re.match(r"\s*(?:less|fewer)\b", text[match.end():], re.I):
                continue
            # "i'll ping you at 5?" asks; "i'll ping you at 5, ok?" commits.
            if text.endswith("?") and not re.search(r"[,;]", text[match.end():]):
                continue
            own = _FOR_A_TIME.sub(" ", text)
            if needs_mark and not _LATER_MARK.search(own):
                continue
            event = _TRIGGER.search(text)
            trigger = event["event"].strip() if event else ""
            # A tap on a card is no next message of theirs: "once you approve" is a wait like any other.
            theirs = needs_mark and kind == "report" and re.match(r"(?:you|u)\b(?!\s+(?:approve|ok|tap)\b)", trigger)
            if _ON_THEIR_MESSAGE.match(trigger) or theirs:
                continue
            to = next((name for name in match.groups() if name), "")
            later = Later(kind, trigger, to)
            if later not in found:
                found.append(later)
    return tuple(found)


# An explicit request from the owner for an action one of Dom's tools does, and how a reply would claim it done. The
# request is an imperative at the start of a sentence or clause ("set a reminder for 9", "can you add it to my calendar",
# "pls send it to the group"), never a plan ("i'm going to book it"), reported speech or a question about the owner.
# "remember" and "note that" are not requests here: the memory pass records what the owner tells Dom.
_REQUEST_LEAD = (
    r"(?:^|[.!?;\n]\s*|,\s*)"
    r"(?:(?:ok(?:ay)?|hey|so|also|oh|and|then|pls|please|plz|dom)[\s,]+)*"
    r"(?:(?:can|could|would|will)\s+(?:you|u)\s+|(?:i\s+(?:need|want)\s+(?:you|u)\s+to|go\s+ahead\s+and)\s+)?"
    r"(?:(?:please|pls|plz|also|just|quickly)\s+)*"
)
# A word like "book" or "email" can be the subject of a statement ("book was great", "email didn't arrive").
_NOT_NOUN_SUBJECT = (
    r"(?!\s+(?:(?:already|never|just|still)\s+)?(?:"
    r"(?:is|are|was|were|has|have|had|do|does|did)(?:n't)?"
    r"|not|from|says?|said|arrive[ds]?|comes?|came|look(?:s|ed)?|seem(?:s|ed)?|costs?|works?|received"
    r"|will\s+(?:be|follow|have))\b)"
)
_CLAIM_LEAD = (
    r"^\s*(?:(?:ok(?:ay)?|yep|yup|yeah|sure|alright|cool|great|perfect|nice|right)[\s,!]+)*"
    # a short topic first: "Laundry, got it.", "Mum's call, done."
    r"(?:(?!(?:no|not|nope|nah|never|if|when|once|after)\b)[^\W_][\w'-]*(?:\s+[\w'-]+){0,2},\s+)?"
)


_NOT_YET = (
    r"but|or|what|when|which|how|whether|if|not|no|never|didn't|haven't|hasn't|isn't|wasn't|can't|cannot|couldn't|won't"
    r"|yet|need|tell me|lmk|let me know"
)


@dataclass(frozen=True)
class RequestedAction:
    """An action the owner asked for: the tools that do it, and the past-tense verbs a reply claiming it uses."""

    kind: str
    tools: frozenset[str]
    request: re.Pattern[str]
    claim: re.Pattern[str]


def _acknowledgement(words: str) -> str:
    """A bare acknowledgement or one adding a detail, without a question, alternative or qualification."""
    return rf"(?:{words})(?=\W*$|\s*[,;:](?![^.!?\n]*\b(?:{_NOT_YET})\b)|\s+(?:and|now|for)\b)"


CHAT_ACK = re.compile(_CLAIM_LEAD + _acknowledgement(r"got\s+it|noted|will\s+do"), re.I)


def _requested(kind: str, tools: set[str], request: str, verbs: str, acknowledged: str = "") -> RequestedAction:
    """`acknowledged`: words that, standing alone after the request, say it is taken care of ("got it", "locked in")."""
    claim = (
        _CLAIM_LEAD + r"(?:"
        # an acknowledgement that ends the sentence or adds a detail ("got it, 9pm"); never one that goes on to ask,
        # offer a choice or say it isn't done ("noted, what time", "got it, 9 or 10", "noted, but it's past")
        + (_acknowledgement(acknowledged) + "|" if acknowledged else "")
        +
        # "done", "all done ✅", "done, it's in for 9"; never "done for the day"
        r"(?:all\s+)?done(?=\W*$|\s*[,;:]|\s+(?:and|now)\b)"
        r"|(?:you(?:'re|\s+are)\s+)?all\s+set(?=\W*$|\s*[,;:])"
        # "i've set it", "I just booked the table", "i sent it"
        rf"|i(?:'ve|\s+have)?\s+(?:just\s+|already\s+|now\s+)?(?:{verbs})\b"
        # "added it to your calendar", "booked for 7", "sent!"
        rf"|(?:{verbs})(?:\s+(?:it|that|this|them|the|your|a|an|for|to|on|in|up)\b|\W*$)"
        # "reminder set for 9", "it's on your calendar", "the message is sent"
        rf"|(?:(?:the|your)\s+)?(?:it|that|this|reminder|event|message|text|email|booking|goal|task|file)"
        rf"(?:'s|\s+is|\s+has\s+been|'s\s+been)?\s+(?:now\s+)?(?:{verbs}|on\s+(?:the|your|my)\s+(?:calendar|list))\b"
        r")"
    )
    return RequestedAction(
        kind, frozenset(tools), re.compile(_REQUEST_LEAD + rf"(?:{request})", re.IGNORECASE), re.compile(claim, re.IGNORECASE),
    )


# After an explicit reminder, a coordinated calendar command can request a second action in the same sentence.
_CALENDAR_REQUEST = (
    r"(?:add|put|schedule|block|move|reschedule|create|make)\b[^.!?\n]*\b(?:calendar|cal)\b"
    r"|(?:add|put|schedule|create|make)\s+(?:an?\s+|the\s+|that\s+)?(?:event|appointment|meeting)\b"
)
_CALENDAR_JOIN = rf"\band[ \t]+(?=(?:(?:then|also|please|pls)[ \t]+)*(?:{_CALENDAR_REQUEST}))"
# A task directly after the request head counts. An embedded infinitive ("remind me how to use it") doesn't.
_REMINDER_TASK = (
    r"[ \t,:]+(?:(?:please|pls|again)[ \t,]+)*(?:that[ \t]+\w|"
    r"to[ \t]+(?!(?:a|an|the|my|your|our|their|him|her|them|me|us|it)\b)[a-z])"
)
# Look for timing within the reminder clause. The dots in a.m./p.m. are part of the time, not sentence breaks.
_REMINDER_TIMING = (
    rf"(?:(?!{_CALENDAR_JOIN})(?:[ap]\.m\.?|[^.!?;\n]))*?\b(?:{CLOCK_TIME_PATTERN}|{CALENDAR_DAY_PATTERN}|"
    rf"{CALENDAR_DATE_PATTERN}|(?:at|around|by|for|before|after|when[ \t]+it's)[ \t]+{CLOCK_HOUR_PATTERN}|"
    r"(?:at|around)[ \t]+(?:half[ \t]+past|quarter[ \t]+(?:to|past))[ \t]+\w+|"
    r"noon|midnight|daily|weekly|monthly|every[ \t]+\w+|"
    rf"{RELATIVE_TIME_PATTERN}|"
    r"(?:before|after)[ \t]+[a-z]\w*|"
    r"when[ \t]+(?:i|we|you|they)[ \t]+(?:get|wake|leave|arrive|land|finish|reach|return)\b)\b"
)
_REMINDER_REQUEST = (
    r"(?:remind[ \t]+(?:me|us)"
    r"|(?:set|add|make|create|schedule|put)[ \t]+(?:up[ \t]+|in[ \t]+)?(?:\S+[ \t]+){0,2}?reminders?"
    r"|(?:(?:i[ \t]+)?(?:need|want)|(?:give|send|drop|get)[ \t]+(?:me|us))[ \t]+(?:an?[ \t]+)?reminder)\b"
    rf"(?={_REMINDER_TASK}|{_REMINDER_TIMING})"
)
_CALENDAR_CONTINUATION = re.compile(_CALENDAR_JOIN, re.IGNORECASE)


REQUESTED_ACTIONS = (
    _requested(
        "reminder", {"remind"}, _REMINDER_REQUEST, r"set|added|scheduled|created|made|put",
        r"got\s+it|locked\s+in|noted|sorted|you(?:'re|\s+are)\s+covered|consider\s+it\s+done|will\s+do",
    ),
    _requested(
        "calendar", {"calendar"},
        _CALENDAR_REQUEST,
        r"added|put|booked|scheduled|rescheduled|moved|blocked|created|made",
    ),
    _requested("booking", {"booking", "calendar"}, rf"book\b(?!\s+club\s+(?:is|was)\b){_NOT_NOUN_SUBJECT}",
               r"booked|set|saved|scheduled"),
    _requested(
        "send", {"message_chat", "gmail", "files", "drive"},
        # "send me a reminder" asks for a reminder, not a message.
        rf"(?:send|forward|relay|email|text|message|dm|draft)\b(?![ \t]+(?:me|us)[ \t]+(?:an?[ \t]+)?reminders?\b)"
        rf"{_NOT_NOUN_SUBJECT}",
        r"sent|messaged|texted|emailed|forwarded|relayed|drafted|passed",
    ),
    _requested(
        "delete", {"calendar", "files", "drive", "goals", "remind", "desktop_task_control"},
        # "cancel that" or "scrap that" alone calls off the request itself
        r"(?:delete|remove)\b|get\s+rid\s+of\b"
        rf"|(?:cancel(?!\s+culture\s+(?:is|was)\b)|clear(?!\s+(?:skies|enough)\b)|scrap)\b"
        rf"{_NOT_NOUN_SUBJECT}(?!\s+(?:that|this)\s*(?:[,.!;]|$))",
        r"deleted|removed|cancell?ed|cleared|scrapped|gone",
    ),
    _requested(
        # Only about the pitches themselves, never about a plugin ("don't suggest the jetbrains plugin"): a fallback hit
        # makes Dom call the tool, which turns all pitches off.
        "plugin_pitches", {"plugin_pitches"},
        r"(?:stop|quit|no\s+more|don'?t|do\s+not|enough(?:\s+with)?)\s+(?:the\s+|your\s+|these\s+)?plugin\s+(?:pitch|suggestion|offer)\w*\b"
        r"|(?:stop|quit|don'?t|do\s+not|no\s+more)\s+(?:pitching|suggesting|offering)\s+(?:me\s+)?(?:any\s+|more\s+|new\s+)?plugins\b(?!\s+(?:for|to|in|on|that|which)\b)"
        r"|(?:turn|switch)\s+(?:off|on)\s+(?:the\s+|your\s+)?plugin\s+pitch(?:es|ing)?\b"
        r"|(?:start|resume)\s+(?:pitching|suggesting|offering)\s+(?:me\s+)?plugins\b(?!\s+(?:for|to|in|on|that|which)\b)",
        r"turned|switched|stopped|paused|saved|disabled|enabled",
        r"got\s+it|noted|will\s+do|sure\s+thing|no\s+more\s+(?:plugin\s+)?pitches",
    ),
    _requested(
        # The owner's rules about what Dom carries between chats (cross-chat §5.4): "stop pinging me from the book
        # club", "never pass work stuff to the family group", "it's fine to tell Mei things from trivia".
        "rule", {"between_chats"},
        r"(?:stop|quit|no\s+more|don'?t|do\s+not|never)\s+(?:\w+\s+){0,2}?(?:ping|alert|bug|bother)(?:ing|s)?\s+me\b"
        r"|(?:stop|don'?t|do\s+not|never)\s+(?:\w+\s+){0,2}?pass(?:ing)?\s+(?:\S+\s+){0,4}?(?:on|to)\b"
        r"|(?:it'?s\s+(?:fine|ok(?:ay)?)|you\s+can|feel\s+free)\s+to\s+(?:tell|pass|ping)\b"
        # follow-ups: "stop checking in on Sam", "no more check-ins", "don't follow up on book club stuff"
        r"|(?:stop|quit|no\s+more|don'?t|do\s+not|never)\s+(?!forget\b|remember\b)(?:\w+\s+){0,2}?"
        r"(?:check(?:ing)?[\s-]+(?:in|back)|check-?ins?|follow(?:ing)?[\s-]+ups?)\b",
        r"saved|stopped|turned\s+off|muted",
        r"got\s+it|noted|will\s+do|understood|sure\s+thing|you\s+got\s+it|won'?t\s+happen\s+again"
        # saying he will stop is a claim too, and needs a saved rule behind it
        r"|i(?:'ll|\s+will)\s+stop\b[^.!?\n]*|i\s+won'?t\s+(?:\w+\s+)?(?:check|ask|ping|follow|bring|bother|pass)\b[^.!?\n]*"
        r"|no\s+more\s+(?:check-?ins?|follow-?ups?|pings?)\b[^.!?\n]*",
    ),
    _requested(
        "goal", {"goals", "remind"},
        r"(?:add|create|make|set|start|track|log)\s+(?:up\s+)?(?:\S+\s+){0,2}?(?:goals?|tasks?|to-?dos?)\b",
        r"added|created|made|set|saved|logged|started|tracked",
    ),
)


def requested_actions(text: str) -> tuple[RequestedAction, ...]:
    """The tool actions the owner's message plainly asks Dom to do."""
    text = text.replace("’", "'")
    requested = tuple(action for action in REQUESTED_ACTIONS if action.request.search(text))
    if any(action.kind == "reminder" for action in requested) and not any(action.kind == "calendar" for action in requested):
        calendar = next(action for action in REQUESTED_ACTIONS if action.kind == "calendar")
        if any(calendar.request.match(text[join.end():]) for join in _CALENDAR_CONTINUATION.finditer(text)):
            requested += (calendar,)
    return requested


def completion_sentences(text: str, unbacked: tuple[RequestedAction, ...]) -> Iterator[tuple[int, int]]:
    """Spans of sentences claiming one of `unbacked` done. Questions and quoted words are left alone."""
    if not unbacked:
        return
    masked = _QUOTED.sub(lambda quoted: " " * len(quoted.group()), text.replace("’", "'"))
    for sentence in _SENTENCE.finditer(masked):
        words = sentence.group().rstrip()
        if not words.endswith("?") and any(action.claim.match(words) for action in unbacked):
            yield sentence.span()


def fold_bubbles(value: object, limit: int) -> object:
    """Bubbles as the model wrote them, read for Actions: a bubble written as a bare string is read as its text, a
    bubble imitating media is dropped, and extra bubbles beyond `limit` join the last allowed bubble. The joined bubble
    keeps the reply link of the first one it joins, and unsends itself only when every one it joins would (at the
    earliest of their times). Telegram renders and splits each logical bubble at delivery time."""
    if not isinstance(value, list):
        return value
    # A plain string and a bubble with only a text field mean the same thing.
    value = [{"text": item} if isinstance(item, str) else item for item in value]
    # A bubble that imitates how media looks in the chat window ("[photo] ...", <media kind=...>) stands in for
    # media that was never made: drop it rather than send machinery as text.
    value = [item for item in value
             if not (isinstance(item, dict) and isinstance(item.get("text"), str) and fake_media(item["text"]))]
    if len(value) > limit:
        tail = value[limit - 1:]
        if not all(isinstance(item, dict) and isinstance(item.get("text"), str) for item in tail):
            raise ValueError(f"at most {limit} bubbles")
        merged = {"text": "\n\n".join(item["text"].strip() for item in tail if item["text"].strip())}
        if isinstance(reply_to := tail[0].get("reply_to"), int) and not isinstance(reply_to, bool):
            merged["reply_to"] = reply_to
        unsend = [item.get("delete_after") for item in tail]
        if all(isinstance(after, (int, float)) and not isinstance(after, bool) for after in unsend):
            merged["delete_after"] = min(unsend)
        value = [*value[: limit - 1], merged]
    return value


# Same valid JSON example for the initial prompt, after tool results and on format retries.
TEXT_REPLY = '{"bubbles":["message text"]}'

# What stands in for a reply whose every sentence promised media nothing carries.
NOTHING_LEFT = "Can't send that right now."


# A line that starts with the name of a private field, as the field is spelled.
NOTE_LINE = re.compile(r"""^[ \t]*["'`*]*(elsewhere|side_summary)["'`*]*[ \t]*:""", re.MULTILINE)


class Actions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    no_response: bool = False
    private: bool = Field(default=False, strict=True)
    react: str | None = None
    sticker: str | None = Field(default=None, min_length=1, max_length=64, strict=True)
    gif: str | None = Field(default=None, min_length=1, max_length=50, strict=True)
    voice: str | None = Field(default=None, min_length=1, max_length=600, strict=True)
    video_note: VideoNote | None = None
    image: str | None = Field(default=None, min_length=1, max_length=300, strict=True)
    image_place: str | None = Field(default=None, strict=True)  # the key of a known place the image is set in
    outfit: str | None = Field(default=None, min_length=1, max_length=64, strict=True)
    bubbles: list[Bubble] = Field(default_factory=list)
    elsewhere: str | None = None
    side_summary: str | None = None  # on a side-thread turn: where the thread stands, for the main chat (dom.side_threads)

    @field_validator("image_place", mode="before")
    @classmethod
    def _a_key_or_nothing(cls, value: object) -> object:
        """A place is a key from the turn note's list; anything else is no place, never a repair round."""
        return value if isinstance(value, str) and PLACE_KEY.fullmatch(value) else None

    @field_validator("elsewhere", "side_summary", mode="before")
    @classmethod
    def _optional_elsewhere(cls, value: object) -> object:
        """The elsewhere and side-summary lines are optional: a wrongly typed one is dropped instead of costing the reply
        a repair round."""
        return value if isinstance(value, str) or value is None else None

    @model_validator(mode="before")
    @classmethod
    def _notes_written_as_text(cls, data: object) -> object:
        """Models write their private note as chat text ("elsewhere: Fran asked about...") instead of in its field. It is
        never sent: such a line, with whatever follows it in that bubble, moves to the field when that is empty."""
        if not isinstance(data, dict) or not isinstance(data.get("bubbles"), (list, tuple)):
            return data
        kept, notes = [], {}
        for bubble in data["bubbles"]:
            text = bubble.get("text") if isinstance(bubble, dict) else getattr(bubble, "text", bubble)
            match = NOTE_LINE.search(text) if isinstance(text, str) else None
            if match is None:
                kept.append(bubble)
                continue
            notes.setdefault(match.group(1), text[match.end():].strip())
            if said := text[:match.start()].strip():
                kept.append({**bubble, "text": said} if isinstance(bubble, dict)
                            else said if isinstance(bubble, str) else bubble.model_copy(update={"text": said}))
        if not notes:
            return data
        return {**data, "bubbles": kept, **{name: note for name, note in notes.items() if note and not data.get(name)}}

    @field_validator("gif", "sticker", "voice", "image", "outfit", mode="before")
    @classmethod
    def _blank_media_is_none(cls, value: object) -> object:
        """A blank media field is no media, not a malformed answer (bench baseline: `"gif": ""` beside a goodnight cost
        a repair round, which came back with no bubbles)."""
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="before")
    @classmethod
    def _blank_bubbles_beside_more(cls, data: object) -> object:
        """A blank bubble beside a sticker, other media, a reaction or another bubble carries nothing: it is dropped,
        not a malformed answer (R4-3: `{"bubbles": [{"text": ""}], "sticker": "🫥29"}` was put back twice, and the
        sticker lost on the way). Without explicit silence or another valid response, blank text is malformed."""
        if not isinstance(data, dict) or not isinstance(data.get("bubbles"), list):
            return data
        kept = []
        for bubble in data["bubbles"]:
            text = bubble.get("text") if isinstance(bubble, dict) else bubble
            if not isinstance(text, str) or text.strip():
                kept.append(bubble)
        if len(kept) == len(data["bubbles"]):
            return data
        if kept or data.get("no_response") is True or cls._allowed_reaction(data.get("react")) or any(
            (value := data.get(field)) and not (isinstance(value, str) and not value.strip())
            for field in MEDIA_FIELDS
        ):
            return {**data, "bubbles": kept}
        raise ValueError("a text reply needs a nonblank bubble")

    def owner_only(self) -> "Actions":
        """A private reply cannot feed a summary or a mention in another chat."""
        return self.model_copy(update={"private": True, "elsewhere": None, "side_summary": None})

    @staticmethod
    def marked_private(data: object) -> bool:
        """The audience is meaningful even when the rest of a draft fails validation."""
        if not isinstance(data, dict):
            return False
        bubbles = data.get("bubbles")
        return data.get("private") is True or (
            isinstance(bubbles, list) and any(isinstance(b, dict) and b.get("private") is True for b in bubbles)
        )

    @model_validator(mode="before")
    @classmethod
    def _private_in_bubbles(cls, data: object) -> object:
        """Models put "private": true inside each bubble instead of next to them. Privacy covers the whole answer, so
        any bubble marked private makes all of it private; the key is then dropped from the bubbles."""
        if not isinstance(data, dict) or not isinstance(data.get("bubbles"), list):
            return data
        bubbles = data["bubbles"]
        if not any(isinstance(b, dict) and "private" in b for b in bubbles):
            return data
        marked = cls.marked_private(data)
        cleaned = [{k: v for k, v in b.items() if k != "private"} if isinstance(b, dict) else b for b in bubbles]
        return {**data, "bubbles": cleaned, **({"private": True} if marked else {})}

    # The media field set from a bubble written as text (see _media_written_as_text), else None. Such media goes out
    # only if its kind was offered on the turn, and never falls back to text.
    _inferred: str | None = PrivateAttr(default=None)

    @property
    def inferred_media(self) -> str | None:
        return self._inferred

    @model_validator(mode="wrap")
    @classmethod
    def _media_written_as_text(cls, data: object, handler):
        """Models copy how media reads in the chat window ("[photo] a scene", <media kind="photo">) instead of setting
        the action field. The intent is plain, so the first such bubble becomes the action when no media field is set.
        A bubble set to delete itself stays text (dropped by _fold_extra_bubbles), since media can't."""
        inferred = None
        if (isinstance(data, dict) and isinstance(data.get("bubbles"), list)
                and not any(data.get(field) for field in ("voice", "video_note", "image"))):
            for item in data["bubbles"]:
                if isinstance(item, dict) and item.get("delete_after") is not None:
                    continue
                text = item if isinstance(item, str) else item.get("text") if isinstance(item, dict) else None
                match = _MEDIA_LABEL.match(text) if isinstance(text, str) else None
                content = _MEDIA_TAG.sub("", text[match.end():]).strip() if match else ""
                if not content:
                    continue
                kind = match.group(1).lower().replace("_", " ")
                if kind in ("photo", "image", "picture"):
                    inferred, data = "image", {**data, "image": content[:300]}
                elif kind in ("voice", "voice note"):
                    inferred, data = "voice", {**data, "voice": content[:600]}
                elif kind in ("video note", "video"):
                    inferred, data = "video_note", {**data, "video_note": {"text": content[:VIDEO_TEXT_MAX]}}
                break
        actions = handler(data)
        actions._inferred = inferred
        return actions

    def says_nothing(self) -> bool:
        """Whether these actions send nothing: no bubble and no media (a reaction alone answers nothing)."""
        return not self.bubbles and not any(getattr(self, field) for field in MEDIA_FIELDS)

    def _handed_over(self, asked: frozenset[str]) -> frozenset[str]:
        """What a bare hand-over ("here you go") promises: the media asked for (`asked_media`) while the reply carries
        none at all. A GIF sent for a sticker asked for is still something handed over."""
        return frozenset() if any(getattr(self, field) for field in MEDIA_FIELDS) else asked

    def unkept_media_promises(self, asked: frozenset[str] = frozenset()) -> set[str]:
        """The media fields a bubble promises while that field is empty, so the promise has nothing behind it."""
        handover = self._handed_over(asked)
        promised: set[str] = set()
        for bubble in self.bubbles:
            promised |= promised_media(bubble.text, handover)
        return {field for field in promised if not getattr(self, field)}

    def action_promise(self) -> str | None:
        """The first sentence in the bubbles that promises an action Dom is about to do (see promised_action)."""
        return next((found for bubble in self.bubbles if (found := promised_action(bubble.text))), None)

    def completion_claim(self, unbacked: tuple[RequestedAction, ...]) -> str | None:
        """The first sentence claiming one of `unbacked` (requested actions no tool did this turn) done."""
        for bubble in self.bubbles:
            if span := next(completion_sentences(bubble.text, unbacked), None):
                return bubble.text[span[0]:span[1]].strip()[:ACTION_QUOTE_MAX]
        return None

    def without_unkept_media_promises(self, asked: frozenset[str] = frozenset()) -> Actions:
        """These actions with every sentence that promises media nothing carries cut out of the bubbles, and a bubble
        with nothing left dropped. If that leaves the reply with nothing at all, a short honest line stands in."""
        unkept = self.unkept_media_promises(asked)
        handover = self._handed_over(asked)
        bubbles = []
        for bubble in self.bubbles:
            text = bubble.text
            for start, end, kinds in reversed(promising_sentences(text, handover)):
                if kinds & unkept:
                    text = text[:start] + text[end:]
            if text.strip():
                bubbles.append(bubble.model_copy(update={"text": text.strip()}))
        actions = self.model_copy(update={"bubbles": bubbles})
        if not bubbles and not any((self.react, self.sticker, self.gif, self.voice, self.video_note, self.image)):
            actions.bubbles = [Bubble(text=NOTHING_LEFT)]
        return actions

    def without_inferred_media(self) -> Actions:
        """These actions without the media field inferred from a bubble."""
        if self._inferred is None:
            return self
        return self.model_copy(update={self._inferred: None})

    def without_studio_media(self) -> Actions:
        """Drop Studio actions, including special video notes, and their rendering hints."""
        actions = self.model_copy(update={
            "voice": None, "image": None, "video_note": None, "image_place": None, "outfit": None,
        })
        actions._inferred = None
        return actions

    @field_validator("bubbles", mode="before", json_schema_input_type=list[str | Bubble])
    @classmethod
    def _fold_extra_bubbles(cls, value: object) -> object:
        return fold_bubbles(value, MAX_BUBBLES)

    def capped(self, limit: int) -> Actions:
        """These actions with at most `limit` bubbles, the extra ones joined into the last allowed bubble, as
        fold_bubbles joins them when the model's answer is read."""
        if len(self.bubbles) <= limit:
            return self
        merged = fold_bubbles([b.model_dump() for b in self.bubbles], limit)[-1]
        tail = [Bubble(**merged)] if merged["text"] else []
        return self.model_copy(update={"bubbles": [*self.bubbles[: limit - 1], *tail]})

    def without_dashes(self) -> Actions:
        """These actions with every bubble's em and en dashes rewritten (dom.style.scrub_dashes, P1). Only replies the
        model composed pass here; fixed lines and a verbatim /relay are built directly and never touched."""
        bubbles = []
        for bubble in self.bubbles:
            text = scrub_dashes(bubble.text).strip()
            if text:
                bubbles.append(bubble if text == bubble.text else bubble.model_copy(update={"text": text}))
        if bubbles == self.bubbles:
            return self
        return self.model_copy(update={"bubbles": bubbles})

    @field_validator("react", mode="before")
    @classmethod
    def _allowed_reaction(cls, value: object) -> str | None:
        """Telegram rejects any other emoji, so it becomes no reaction rather than a failed API call."""
        if not isinstance(value, str):
            return None
        emoji = value.strip().replace("️", "")  # models write "❤️"; Telegram lists "❤"
        return emoji if emoji in REACTIONS else None


@dataclass(frozen=True)
class SendFile:
    """A desktop result attachment prepared by the host, outside chat model actions."""

    filename: str
    data: bytes


# The owner asks to change the time of a reminder that already exists: a moving verb whose own clause names the reminder
# ("move it", "push back my 5pm reminder", "reschedule the plant one"). The clause stops at a comma or sentence end, so
# "change of plan, remind me at 5 instead" and "change the bedsheets tomorrow, remind me to do it" are new reminders.
MOVE_REMINDER_REQUEST = re.compile(
    r"(?:^|[.!?\n,;])\s*(?:(?:please|(?:can|could|would|will) you)\s+)*"
    r"(?:push\s+it\s+back\b|bring\s+it\s+forward\b|"
    r"(?:move|reschedule|push\s+back|bring\s+forward|change|shift)\b"
    r"(?!\s+of\b)[^.!?,;\n]{0,60}?\b(?:reminders?|ping|nudge|one|it)\b)",
    re.IGNORECASE,
)
