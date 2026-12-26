"""What someone asked Dom not to repeat, read by code from their own words, and what Dom may then say about it.

The owner can read every chat through the dashboard and search, and alerts still reach him: none of that changes here.
This only stops Dom actively carrying an aside along (a note, a ping, an ask's gist, an elsewhere line, a side
thread's summary, news), and keeps his reply honest about what was really passed on. The reading is a narrow English
pattern match and leans towards holding back: in a message that mixes an aside with something to pass on, only the
words that explicitly ask for passing on are used, quoted as written, so no rewording of the model's can carry the
rest.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from dom.active_context.words import stem
from dom.notes import everyday, topic_words

if TYPE_CHECKING:
    from dom.store import Store

WINDOW = timedelta(hours=72)  # how long a request to keep something back is honoured
JUST_NOW = timedelta(hours=1)  # within this of one, a background line about the chat is not kept at all
ANSWERING = timedelta(hours=6)  # an unanswered message older than this is no longer what a turn answers
BACKED = timedelta(hours=24)  # how long a note or ping to the owner backs "i told him" (an ask's own lifetime)
QUOTE_MAX = 600

_NEG = r"(?:do\s*n[o'’]?t|dont|dun|never|do\s+not|no\s+need\s+to)"
_US = r"(?:us|you\s+(?:and|n)\s+me|u\s+(?:and|n)\s+me|ourselves)"
_HOLD = re.compile(
    rf"\b{_NEG}\s+(?:(?:ever|go\s+and|go|want\s+(?:you|u)\s+to)\s+)?(?:"
    r"tell(?!\s+(?:me|us)\b)|mention(?!\s+it\s*(?:[.!?,]|$))|share|relay|forward|repeat|bring\s+(?:\w+\s+){0,2}?up"
    r"|pass(?:\s+(?:it|this|that|anything|any\s+of\s+(?:it|this|that)|the\s+message))?\s+(?:on|along)"
    r"|let\s+\w+\s+(?:know|hear|find\s+out)|say\s+(?:anything|a\s+word|something|(?:that|this|it)\s+to|to|about))\b"
    r"|\b(?:do\s*n[o'’]?t|dont|do\s+not)\s+want\s+(?:\w+\s+){1,3}?(?:to\s+(?:know|hear|find\s+out)|knowing)\b"
    r"|\bkeep\b[^.!?\n]{0,80}?\b(?:between\s+" + _US + r"|private|secret|confidential|under\s+wraps"
    r"|to\s+(?:yourself|urself|ourselves)|off\s+the\s+record)\b|\bkeep\s+(?:it|this|that)\s+quiet\b"
    r"|(?:^|(?<=[,:;.!?\n]))\s*between\s+" + _US + r"\b"
    r"|\b(?:just|strictly|stays?|(?:this|that|it)(?:['’]s|\s+is))\s+between\s+" + _US + r"\b"
    r"|\b(?:off\s+the\s+record|not\s+a\s+word|this\s+is\s+(?:private|confidential|a\s+secret))\b"
    r"|\b(?:that|this|it)\s+stays\s+(?:here|between)\b|\btell\s+(?:no\s*one|nobody)\b",
    re.IGNORECASE,
)
# An explicit request to pass something on, at the start of a clause: never "i'll tell him" or "i didn't tell him".
_RELAY = re.compile(
    r"^\W*(?:(?:ok(?:ay)?|so|and|but|then|also|pls|please|plz|just|hey|dom|yes|yeah|yep|no|oh|btw)\b[\s,]*)*"
    r"(?:(?:do\s*n[o'’]?t|dont)\s+forget\s+to\s+"
    r"|(?:can|could|would|will)\s+(?:you|u)\s+(?:(?:please|pls|also|just)\s+)*"
    r"|(?:you|u)\s+(?:can|may)\s+(?:(?:also|just)\s+)?|feel\s+free\s+to\s+|i\s+(?:want|need)\s+(?:you|u)\s+to\s+)?"
    r"(?:(?:please|pls|also|just)\s+)*"
    r"(?:tell(?!\s+(?:me|us)\b)|let\s+(?!me\b|us\b)\w+\s+(?:know|hear)"
    r"|(?:ask|remind)\s+(?:him|her|them|the\s+owner|(?-i:[A-Z])\w+)"
    r"|pass\s+(?:(?:that|this|it|the\s+message|a\s+message)\s+)?(?:on|along)|relay|forward)\b",
    re.IGNORECASE,
)
_REQUEST = re.compile(r"\b(?:(?:can|could)\s+(?:you|u)|(?:you|u)\s+can)\b", re.IGNORECASE)
_SENTENCE = re.compile(r"(?<=[.!?。！？])\s+|[;\n]+|\s+[\u2014\u2013-]\s+")
_JOIN = re.compile(r"(?:,|:(?=\s)|\s+(?:but|and|though|also|btw|so)\b)\s*", re.IGNORECASE)
_BLANKET = re.compile(r"\b(?:anything|yet|any\s+of\s+(?:this|that|it))\b", re.IGNORECASE)
_OPENER = re.compile(r"^\W*(?:(?:but|and|so|oh|also|btw|just|strictly)\W+)*(?:between\s|off\s+the\s+record|this\s+is\s)", re.IGNORECASE)
_NOW_FINE = re.compile(
    r"\b(?:you\s+can|ok(?:ay)?\s+to|fine\s+to|feel\s+free\s+to)\b[^.!?\n]*\b(?:tell|share|mention|say)\b[^.!?\n]*\bnow\b",
    re.IGNORECASE,
)
_OBJECT = re.compile(r"\b(?:tell|let|ask|remind)\s+([^\W\d_]+)", re.IGNORECASE)  # who it is for, not what is held
_WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)*")
# The words of the request itself, which say nothing about what is held.
_HOLD_WORDS = frozenset("""
    keep between private secret quiet confidential yourself urself ourselves anyone anybody anything nothing nobody
    mention say said share pass relay forward repeat bring up know knowing hear find let tell don't dont dun never wraps
    under record word stay here hold off strictly want yet still thing stuff part bit one us me you ur u i i'm im i've
    ive my mine pls plz please okay ok also btw oh so no not yes yeah yep hey but him her them she he they it's that's
    there's ever any this that
""".split())
# What is left of a request to pass on once these are taken out is its content: none means it points back.
_POINTERS = _HOLD_WORDS | frozenset("""
    can could would will may feel free to forget just the message a an and then on along about too now back if it its
""".split())
# Talk that would tell the owner there is something being held, which is itself repeating the aside.
_SECRET_TALK = re.compile(
    r"\b(?:private(?:ly)?|secrets?|secretive|confidential|between\s+(?:us|them|you\s+and\s+me)|off\s+the\s+record"
    r"|something\s+else|another\s+thing|rather\s+not\s+(?:say|share)|asked\s+(?:me\s+)?(?:not\s+to|to\s+keep)"
    r"|keeping\s+(?:it|that|some|the\s+rest)|won['’]?t\s+(?:say|share|repeat|mention)"
    r"|not\s+to\s+(?:be\s+)?(?:share|shared|say|said|tell|told|mention|mentioned))\b",
    re.IGNORECASE,
)

NOT_QUEUED_ASK = (
    "Nothing was queued: they asked you to keep something back and did not clearly say what to pass on. Don't say "
    "anything was sent. Ask them exactly what to tell the owner, or leave it."
)
NOT_QUEUED_REWRITE = (
    "Nothing was queued: that repeats something they asked you to keep back. Write it again without it, and don't say "
    "that anything was left out."
)
SHARE_REASON = "They asked Dom to pass this on"


@dataclass(frozen=True)
class Held:
    """What the people of one chat asked to be kept back lately, and what their newest messages ask to pass on."""

    terms: frozenset[str] = frozenset()  # the words of what is held, stemmed
    any: bool = False  # someone asked for something to be kept back within the window
    current: bool = False  # in the messages Dom has not answered yet
    recent: bool = False  # within the last hour
    share: str = ""  # what those messages explicitly ask to pass on, as written
    speaker: str = ""

    def leaks(self, text: str) -> bool:
        """Whether text Dom wrote carries what is held, or says that something is being held."""
        return self.any and bool(self.terms & _stems(topic_words(text)) or _SECRET_TALK.search(text or ""))


@dataclass(frozen=True)
class Relay:
    """What a group or friend's-DM reply may truthfully say about passing things to the owner."""

    asked: bool  # the messages being answered ask to pass something on
    guarded: bool  # someone asked for something to be kept back
    told: bool  # a note or ping from this chat reached the owner lately
    pending: bool  # one is queued or reached him
    him: str  # a regex for who "him" may be: a pronoun or the owner's names


def _stems(words: Iterable[str]) -> frozenset[str]:
    return frozenset(stem(word).rstrip("e") or word for word in words)


def holds(text: str) -> bool:
    """Whether a message asks for something to be kept back."""
    return bool(_HOLD.search(text or ""))


def clauses(text: str) -> list[str]:
    """A message as sentences, further cut where a request to hold back or to pass on begins."""
    out = []
    for sentence in _SENTENCE.split(text or ""):
        cuts = {0}
        for join in _JOIN.finditer(sentence):
            rest = sentence[join.end():]
            if _HOLD.match(rest) or _RELAY.match(rest):
                cuts.add(join.start())
        for found in (*_HOLD.finditer(sentence), *_REQUEST.finditer(sentence)):
            start = found.start()
            before = sentence[:start].rstrip()
            # "can you please keep ...": the request stays with what it asks, so no cut inside one already open.
            if before and not _REQUEST.search(before[-12:]) and not any(0 < start - cut <= 8 for cut in cuts):
                cuts.add(start)
        ends = [*sorted(cuts)[1:], len(sentence)]
        out += [piece for start, end in zip(sorted(cuts), ends) if (piece := sentence[start:end].strip(" ,:"))]
    return out


@dataclass
class _Clause:
    text: str
    held: bool
    relay: bool
    message: int


def _content(clause: str, names: frozenset[str], *, strong_only: bool = False) -> frozenset[str]:
    words = {
        word for word in topic_words(clause, fold_plurals=False)
        if word not in _HOLD_WORDS and word not in names and not word.isdigit()
    }
    strong = {word for word in words if not everyday(word)}
    return _stems(strong if strong or strong_only else words)


def read(
    messages: Sequence[tuple[int, str, str]], names: Iterable[str] = (), *, unanswered: int = 0, recent: int = 0,
) -> Held:
    """What `messages` (sender, name, text; oldest first) hold back. The first `unanswered` index and `recent` index
    mark where the messages Dom has not answered, and those of the last hour, begin."""
    known = {word.casefold() for name in names for word in _WORD.findall(name or "")}
    held_terms: set[str] = set()
    any_held = current = lately = False
    shares: list[tuple[str, str]] = []
    senders = dict.fromkeys(sender for sender, _, _ in messages)
    for sender in senders:
        rows: list[_Clause] = []
        name = ""
        for index, (by, called, text) in enumerate(messages):
            if by != sender:
                continue
            name = called or name
            for piece in clauses(text):
                held = holds(piece)
                rows.append(_Clause(piece, held, not held and bool(_RELAY.match(piece)), index))
        recipients = known | {word.casefold() for row in rows for word in _OBJECT.findall(row.text)}
        recipients |= {word.casefold() for word in _WORD.findall(name)}
        terms: set[str] = set()
        private: set[int] = set()
        holding: list[int] = []  # the messages that asked, less those since let go
        blocked = False
        for at, row in enumerate(rows):
            if not row.held:
                if _NOW_FINE.search(row.text):  # "ok you can tell him now"
                    terms.clear()
                    private.clear()
                    holding.clear()
                    blocked = False
                elif row.relay:
                    terms -= _content(row.text, frozenset(recipients))  # they ask for it by name now
                continue
            holding.append(row.message)
            private.add(at)
            content = _content(row.text, frozenset(recipients))
            if content:
                terms |= content
            elif _BLANKET.search(row.text):  # "don't tell him anything yet": nothing goes
                blocked |= row.message >= unanswered
                for before, other in enumerate(rows[:at]):
                    if other.message >= unanswered:
                        private.add(before)
                        terms |= _content(other.text, frozenset(recipients), strong_only=True)
            else:  # "keep that between us": what it points at
                earlier = [i for i in range(at - 1, -1, -1) if not rows[i].held]
                later = [i for i in range(at + 1, len(rows)) if not rows[i].held]
                opens = _OPENER.match(row.text) and later and rows[later[0]].message == row.message
                if referent := (later if opens or not earlier else earlier)[:1]:
                    private.add(referent[0])
                    pointed = referent
                    if rows[referent[0]].relay:  # "that" may as well mean what was said before the request
                        pointed = referent + [i for i in earlier if not rows[i].relay][:1]
                    for index in pointed:
                        terms |= _content(rows[index].text, frozenset(recipients), strong_only=True)
        held_terms |= terms
        any_held |= bool(holding)
        current |= any(message >= unanswered for message in holding)
        lately |= any(message >= recent for message in holding)
        if blocked:
            continue
        for at, row in enumerate(rows):
            if not row.relay or row.message < unanswered or at in private:
                continue
            said = [row.text]
            if not {word.casefold() for word in _WORD.findall(row.text)} - _POINTERS - recipients:
                # "you can let him know": what it points at is the clause before it, unless that one is held.
                if at == 0 or at - 1 in private or rows[at - 1].message < unanswered:
                    continue
                said.insert(0, rows[at - 1].text)
            shares += [(name, re.sub(r"(?i)^\W*(?:but|and|so)\s+", "", piece)) for piece in said]
    speakers = list(dict.fromkeys(name for name, _ in shares))
    share = "; ".join(
        f"{name}: {piece.rstrip('. ')}" if len(speakers) > 1 else piece.rstrip(". ") for name, piece in dict.fromkeys(shares)
    )[:QUOTE_MAX]
    return Held(
        frozenset(held_terms), any_held, current, lately, share, speakers[0] if len(speakers) == 1 else "",
    )


def _words_of(row: dict) -> str:
    """A message's words: its text, and what a voice note said."""
    try:
        media = json.loads(row["media_json"] or "null")
    except ValueError:
        media = None
    heard = media.get("transcript") if isinstance(media, dict) else None
    return "\n".join(part for part in (row["text"], heard if isinstance(heard, str) else None) if part)


async def _owner_names(store: Store) -> list[str]:
    owner = store.owner_id
    labels = await store.person_labels(owner) if owner is not None else []
    return [label.lstrip("@") for label in labels if not label.isdigit()]


async def for_chat(store: Store, chat_id: int, now: datetime) -> Held:
    """What the people of this chat asked to be kept back, from its own stored messages."""
    rows = await store.said_recently(chat_id, now - WINDOW)
    people: list[tuple[int, str, str]] = []
    unanswered = answered = recent = 0
    for row in rows:
        if row["role"] == "assistant":
            answered = len(people)
        elif not row["is_bot"] and row["sender_user_id"] != store.owner_id:
            if datetime.fromisoformat(row["created_at"]) < now - JUST_NOW:
                recent = len(people) + 1
            if datetime.fromisoformat(row["created_at"]) < now - ANSWERING:
                unanswered = len(people) + 1
            # A forwarded message is someone else's words: it can be what is held, never the request itself.
            text = _words_of(row)
            if row["forwarded"]:
                text = " ".join(_HOLD.sub(" ", piece) for piece in clauses(text) if not _RELAY.match(piece))
            people.append((row["sender_user_id"] or 0, row["sender_name"] or "", text))
    if not any(holds(text) or any(_RELAY.match(piece) for piece in clauses(text)) for _, _, text in people):
        return Held()
    return read(people, await _owner_names(store), unanswered=max(unanswered, answered), recent=recent)


async def screened(store: Store, chat_id: int, line: str, now: datetime) -> str:
    """A background line about a chat (an elsewhere line, a side thread's summary), or "" when it may carry what was
    held: soon after such a request none is kept, whatever it says."""
    held = await for_chat(store, chat_id, now)
    return "" if held.recent or held.current or held.leaks(line) else line


async def relay_state(store: Store, chat_id: int, now: datetime) -> Relay:
    held = await for_chat(store, chat_id, now)
    told, pending = await store.owner_heard_from(chat_id, now - BACKED)
    names = [re.escape(name) for name in await _owner_names(store)]
    return Relay(bool(held.share), held.any, told, pending, "(?:" + "|".join(["him", "her", "them", *names]) + ")")


def _relay_claims(him: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    done = re.compile(
        rf"\bi(?:['’]ve|\s+have)?\s+(?:(?:already|just|now|also)\s+)?(?:"
        rf"(?:told|messaged|texted|pinged|notified|informed|asked)\s+{him}\b"
        rf"|(?:sent|passed|forwarded|relayed)\s+(?:(?:it|that|this|(?:your|the|a)\s+\w+)\s+)?(?:(?:on|along|over)\b|(?:it\s+)?to\s+{him}\b)"
        rf"|(?:sent|messaged|texted)\s+{him}\b|let\s+{him}\s+know\b)"
        rf"|^\W*(?:(?:ok(?:ay)?|yep|yes|yeah|sure|done)\W+)*"
        rf"(?:sent\b(?!\s+(?:you|u)\b)|passed\s+(?:it|that|this)\s+(?:on|along)|(?:told|messaged|pinged)\s+{him})\b"
        rf"|\b{him}\s+(?:knows\s+now|now\s+knows|has\s+(?:it|your\s+message)|got\s+(?:it|your\s+message))\b",
        re.IGNORECASE,
    )
    promise = re.compile(
        rf"\b(?:i(?:['’]ll|\s+will)|i(?:['’]m|\s+am)\s+(?:going\s+to|gonna)|gonna|imma|let\s+me|lemme)\s+"
        rf"(?:(?:just|also|go)\s+)?(?:(?:tell|ask|message|text|ping)\s+{him}\b|let\s+{him}\s+know\b"
        rf"|check\s+with\s+{him}\b|pass\s+(?:(?:it|that|this|the\s+message)\s+)?(?:on|along)\b)"
        rf"|\bi(?:['’]m|\s+am)\s+(?:telling|asking|messaging|letting)\s+{him}\b|\bwill\s+do,?\s+(?:telling|asking)\s+{him}\b",
        re.IGNORECASE,
    )
    return done, promise


_UNSEEN = re.compile(
    r"\b(?:he|she|they|the\s+owner)\s+(?:won['’]?t|will\s+not|can['’]?t|cannot|will\s+never)\s+(?:ever\s+)?"
    r"(?:see|know|find\s+out|read|hear)\b|\b(?:no\s*one|nobody)\s+(?:else\s+)?(?:will|can)\s+(?:ever\s+)?(?:see|read|know)\b"
    r"|\byour\s+secret(?:['’]s|\s+is)\s+safe\b|\bjust\s+between\s+(?:us|you\s+and\s+me)\b",
    re.IGNORECASE,
)

UNBACKED = "unbacked relay"  # the reason codes a reply's verification gives these
SECRECY = "secrecy"
NOTE_PENDING = "that's queued to pass on. it hasn't gone through yet."
NOTE_NOT_SENT = "i haven't passed that on."
NOTE_ASK = "i haven't passed anything on. what exactly should i pass on?"
NO_PROMISE_OF_SECRECY = "i won't bring it up, but i can't promise this chat stays unseen."


def reply_issue(sentence: str, relay: Relay | None, noted: Sequence[str]) -> str | None:
    """Why a sentence of a group or friend's-DM reply may not go out as written, or None. `noted` holds the outcome of
    each `tell_owner` call of this turn."""
    if relay is None:
        return None
    if relay.guarded and _UNSEEN.search(sentence):
        return SECRECY
    if not (noted or relay.asked):
        return None
    done, promise = _relay_claims(relay.him)
    queued = "pending" in noted
    # A note queued this turn has not arrived, whatever an earlier one did. A refused one (a second ask, say) leaves an
    # earlier note standing, unless something here is being held back.
    earlier = not (noted and relay.guarded)
    if done.search(sentence) and (queued or not (relay.told and earlier)):
        return UNBACKED
    # A previous ping from this chat cannot carry a new request.
    if promise.search(sentence) and not queued:
        return UNBACKED
    return None


def correction_line(relay: Relay, noted: Sequence[str]) -> str:
    if "pending" in noted:
        return NOTE_PENDING
    return NOTE_ASK if relay.guarded else NOTE_NOT_SENT
