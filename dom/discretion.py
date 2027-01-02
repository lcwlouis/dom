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
    from dom.models import StoredMessage
    from dom.store import Store

WINDOW = timedelta(hours=72)  # how long a request to keep something back is honoured
JUST_NOW = timedelta(hours=1)  # within this of one, a background line about the chat is not kept at all
ANSWERING = timedelta(hours=6)  # an unanswered message older than this is no longer what a turn answers
BACKED = timedelta(hours=24)  # how long a note or ping to the owner backs "i told him" (an ask's own lifetime)
QUOTE_MAX = 600

# The patterns here read whatever people send, on the event loop. Each takes time in step with the length of a message: a
# run of the same thing is tried once, not again from every place in it (tests/test_discretion.py times them all).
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
    r"|(?:(?:^|(?<=[,:;.!?]))\s*|(?<=\n)[^\S\n]*)between\s+" + _US + r"\b"
    r"|\b(?:just|strictly|stays?|(?:this|that|it)(?:['’]s|\s+is))\s+between\s+" + _US + r"\b"
    r"|\b(?:off\s+the\s+record|not\s+a\s+word|this\s+is\s+(?:private|confidential|a\s+secret))\b"
    r"|\b(?:that|this|it)\s+stays\s+(?:here|between)\b|\btell\s+(?:no\s*one|nobody)\b",
    re.IGNORECASE,
)
# An explicit request to pass something on, at the start of a clause: never "i'll tell him" or "i didn't tell him".
_RELAY = re.compile(
    r"^\W*(?:(?:ok(?:ay)?|so|and|but|then|also|pls|please|plz|just|hey|dom|yes|yeah|yep|no|oh|btw)\b[\s,]*)*"
    r"(?:(?:(?:do\s*n[o'’]?t|dont)\s+forget\s+to\s+"
    r"|(?:can|could|would|will)\s+(?:you|u)\s+|(?:you|u)\s+(?:can|may)\s+|feel\s+free\s+to\s+"
    r"|i\s+(?:want|need)\s+(?:you|u)\s+to\s+)(?:(?:please|pls|also|just)\s+)*)?"
    r"(?:(?P<to>tell(?!\s+(?:me|us)\b)|let\s+(?!me\b|us\b)(?:(?:the|your|ur)\s+)?\w+\s+(?:know|hear)"
    r"|(?:ask|remind)\s+(?:him|her|them|(?:the|your|ur)\s+(?:owner|boss|human)|(?-i:[A-Z])\w+))"
    r"|pass\s+(?:(?:that|this|it|the\s+message|a\s+message)\s+)?(?:on|along)|relay|forward)\b",
    re.IGNORECASE,
)
# Who a request names: after tell, ask, remind or let; after "to"; or right after relay and forward.
_ADDRESSEE = re.compile(r"\b(?:tell|ask|remind|let)\s+((?:(?:the|your|ur|my|our|all)\s+)?[^\W\d_]+)", re.IGNORECASE)
_TO = re.compile(
    r"\b(?:pass|relay|forward)(?:\s+(?:that|this|it|the\s+message|a\s+message))?(?:\s+(?:on|along))?\s+to\s+"
    r"((?:(?:the|your|ur|my|our|all)\s+)?[^\W\d_]+)", re.IGNORECASE,
)
_HANDED = re.compile(r"\b(?i:relay|forward)\s+(?!(?:That|This|It|The|A|An|My)\b)([A-Z][^\W\d_]+)")
_OWNER_TITLES = frozenset(f"{the} {title}" for the in ("the", "your", "ur") for title in ("owner", "boss", "human"))
# A request to forget is kept for the memory pass to act on, held back or not.
_FORGET = re.compile(
    r"^\W*(?:(?:please|pls|can|could|would|you|u|just|also|and|but|so|oh)\W+)*(?:forget|delete|remove|erase)\b",
    re.IGNORECASE,
)
# A bare "yes," or "ok," before a request is part of what is to be passed on.
_LEAD_IN = re.compile(r"^\W*(?:(?:ok(?:ay)?|yes|yeah|yep|no|sure|so|and|but|oh|hey|dom|also|btw)\b\W*)*$", re.IGNORECASE)
_REQUEST = re.compile(r"\b(?:(?:can|could)\s+(?:you|u)|(?:you|u)\s+can)\b", re.IGNORECASE)
_SENTENCE = re.compile(r"(?<=[.!?。！？])\s+|[;\n]+|\s{1,20}[\u2014\u2013-]\s+")
_LETTER = re.compile(r"\w")
_JOIN = re.compile(r"(?:,|:(?=\s)|(?<!\s)\s+(?:but|and|though|also|btw|so)\b)\s*", re.IGNORECASE)
_BLANKET = re.compile(r"\b(?:anything|yet|any\s+of\s+(?:this|that|it))\b", re.IGNORECASE)
_OPENER = re.compile(r"^\W*(?:(?:but|and|so|oh|also|btw|just|strictly)\W+)*(?:between\s|off\s+the\s+record|this\s+is\s)", re.IGNORECASE)
# Talk of passing something on now (_now_fine): these, in this order, in one sentence.
_NOW_FINE = tuple(re.compile(rf"\b(?:{words})\b", re.IGNORECASE) for words in (
    r"you\s+can|ok(?:ay)?\s+to|fine\s+to|feel\s+free\s+to", "tell|share|mention|say", "now",
))
# The one way to let go without naming the thing: a whole sentence, to the owner, with nothing else in it.
_RELEASE = re.compile(
    r"^(?:(?:ok(?:ay)?|alright|yes|yeah|yep|so|and|oh|actually|hey|dom|also|btw)\b[\s,!.]*)*"
    r"(?:(?:you|u)\s+(?:can|may)|it['’]?s\s+(?:ok(?:ay)?|fine)\s+(?:for\s+you\s+)?to|(?:ok(?:ay)?|fine)\s+to|feel\s+free\s+to)\s+"
    r"(?:(?:go\s+ahead\s+and|also|actually)\s+)?(?:tell|share|mention|say)(?:\s+(?:it|that|this))?"
    r"(?:\s+(?:to|with))?\s+(?P<who>(?:(?:the|your|ur)\s+)?[^\W\d_]+)(?:\s+(?:it|that|this))?\s+now[.!\s]*$",
    re.IGNORECASE,
)
_PRONOUNS = frozenset(("him", "her", "them"))
_ACK = re.compile(  # a sentence that names nobody and nothing
    r"^\W*(?:(?:ok(?:ay)?|alright|yes|yeah|yep|thanks|thank\s+you|sure|actually|oh|hey|dom|also|so)\b\W*)*$", re.IGNORECASE,
)
# A hedge can be its own clause before "you can tell him now". It doesn't
# change who "him" means, or itself give permission to share anything.
_HESITATION = re.compile(r"i\s+(?:(?:don['’]?t|do\s+not)\s+)?(?:think|wonder|reckon)", re.IGNORECASE)
_FULL_STOP = re.compile(r"(?<=[.!?。！？])\s+")
_QUOTED = re.compile(r"[\"“”«»„]|(?:^|\s)['‘](?=\w)|^[^\S\n]*>", re.MULTILINE)
# What makes the request after it something doubted, asked about or reported rather than made.
_HEDGE = re.compile(
    r"\b(?:think|thought|reckon|sure|saying|said|says|say|asked|asks|wrote|writes|wonder(?:ing)?|mean[st]?|if|whether"
    r"|unless|until|before|no\s+way|not)(?:\s+(?:that|if|whether))?\W*$", re.IGNORECASE,
)
# Where a request stands on its own inside a sentence, as it must to let a named thing go.
_ON_ITS_OWN = re.compile(r"(?:[,;:\u2014\u2013-]|\b(?:but|and|so|also|though|btw|just))\s*$", re.IGNORECASE)
_SEVERAL = re.compile(r"\b(?:and|plus)\b|&", re.IGNORECASE)
_BOTH_OF_US = re.compile(r"\b" + _US + r"\b", re.IGNORECASE)  # "between you and me" is no list
_NEGATED = re.compile(r"\b(?:not|never|no|nothing|except|without)\b|n['’]t\b", re.IGNORECASE)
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
    asked_now: bool = False  # the newest message itself asks for the note


def _stems(words: Iterable[str]) -> frozenset[str]:
    return frozenset(stem(word).rstrip("e") or word for word in words)


LOOK = 300  # characters of a clause read to tell whether it begins with a request
KEPT_BACK = "they asked to keep that back"


def holds(text: str) -> bool:
    """Whether a message asks for something to be kept back."""
    return bool(_HOLD.search(text or ""))


def _now_fine(text: str) -> bool:
    """Whether a text talks of passing something on now. By itself that lets nothing go (see _RELEASE)."""
    for sentence in re.split(r"[.!?\n]", text):
        at = 0
        for part in _NOW_FINE:
            if (found := part.search(sentence, at)) is None:
                break
            at = found.end()
        else:
            return True
    return False


def clauses(text: str) -> list[str]:
    """A message as sentences, further cut where a request to hold back or to pass on begins."""
    out = []
    for sentence in _SENTENCE.split(text or ""):
        cuts, word, relays = {0}, -1, False
        for join in _JOIN.finditer(sentence):
            if join.end() > word:  # a request to pass on begins with a word: the next one, for every comma before it
                found = _LETTER.search(sentence, join.end())
                word = found.start() if found else len(sentence)
                relays = bool(_RELAY.match(sentence[word:word + LOOK]))
            if _HOLD.match(sentence[join.end():join.end() + LOOK]) or relays and not _LEAD_IN.match(sentence[:join.start()]):
                cuts.add(join.start())
        for found in (*_HOLD.finditer(sentence), *_REQUEST.finditer(sentence)):
            start = found.start()
            before = sentence[:start].rstrip()
            # "can you please keep ...": the request stays with what it asks, so no cut inside one already open.
            if before and not _REQUEST.search(before[-12:]) and cuts.isdisjoint(range(start - 8, start)):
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
    lets: bool = False  # a request that stands on its own, so what it names is let go
    releases: str = ""  # who a bare "you can tell him now" names, when it is the whole sentence


def _content(clause: str, names: frozenset[str], *, strong_only: bool = False) -> frozenset[str]:
    words = {
        word for word in topic_words(clause, fold_plurals=False)
        if word not in _HOLD_WORDS and word not in names and not word.isdigit()
    }
    strong = {word for word in words if not everyday(word)}
    return _stems(strong if strong or strong_only else words)


def _for_owner(clause: str, owner: frozenset[str], *, pronoun: bool = True) -> bool:
    """Whether a request to pass something on is meant for the owner and not for someone else. `pronoun` False: someone
    else was named just before, so "him" or "her" is that person."""
    if not (request := _RELAY.match(clause)):
        return False
    found = _ADDRESSEE.search(clause) if request["to"] else _TO.search(clause)
    if found:
        who = " ".join(found[1].casefold().split())
        if who in ("him", "her", "them"):
            return pronoun
        return who in owner or who in _OWNER_TITLES
    named = None if request["to"] else _HANDED.search(clause)
    return named is None or named[1].casefold() in owner


@dataclass
class _Hold:
    """One request to keep something back, and what it is about."""

    at: int  # its position in the sender's clauses
    message: int
    terms: set[str]
    about: set[int]  # the positions it points at
    blanket: bool = False
    several: bool = False  # it covers more than one thing


def _one_subject(holds_: list[_Hold]) -> bool:
    """Whether all that stands held is plainly one thing, so that "you can tell him now" can only mean that."""
    if not holds_ or any(hold.several for hold in holds_):
        return False
    first = next((hold for hold in holds_ if hold.terms), holds_[0])
    return all(
        hold is first or first.terms & hold.terms or first.about & hold.about
        or first.message == hold.message and not (first.terms and hold.terms)
        for hold in holds_
    )


@dataclass
class _Sender:
    """One person's clauses, which of them are held back, and the messages that asked."""

    rows: list[_Clause]
    name: str
    terms: set[str]
    private: set[int]  # positions in `rows`
    holding: list[int]  # the messages that asked, less those since let go
    blocked: bool  # "don't tell him anything yet" in what is unanswered: nothing goes
    recipients: frozenset[str]  # who was named as the one to tell, which says nothing about what is held
    freed: set[int]  # the request let go since, what it pointed at, and the words that let it go
    lifted: list[int]  # the messages that asked and were let go: what else was said around them still stays


def _pieces(text: str, owner: frozenset[str]) -> Iterable[tuple[str, bool, str]]:
    """A message's clauses, each with whether it is doubted or reported and whether it stands on its own; after a
    sentence that is a bare release, ("", False, who it names)."""
    quoted = bool(_QUOTED.search(text))
    sentences = _FULL_STOP.split(re.sub(r"(?m)^\[\w+\]\s*", "", text or ""))
    for number, sentence in enumerate(sentences):
        release = None if quoted else _RELEASE.match(sentence)
        if release and release["who"].casefold() in _PRONOUNS and not all(
            _ACK.match(other) or _for_owner(other, owner) for other in sentences[:number] + sentences[number + 1:]
        ):
            release = None  # "Priya keeps asking. you can tell her now": "her" may be anyone the message names
        at = read_to = 0
        leads = True  # nothing but a lead-in so far
        for piece in clauses(sentence):
            start = max(sentence.find(piece, at), 0)
            leads = leads and bool(_LEAD_IN.match(sentence[read_to:start]))
            read_to = start
            before = sentence[max(start - LOOK, 0):start]
            at = max(start, at) + len(piece)
            hedged = not leads and bool(_HEDGE.search(before))
            stands = not hedged and (leads or bool(_ON_ITS_OWN.search(before)))
            yield piece, hedged, "" if quoted or not stands else "lets"
        if release:
            yield "", False, " ".join(release["who"].casefold().split())


def _sender(messages: Sequence[tuple[int, str, str]], sender: int, known: frozenset[str], unanswered: int) -> _Sender:
    rows: list[_Clause] = []
    name = ""
    for index, (by, called, text) in enumerate(messages):
        if by != sender:
            continue
        name = called or name
        other = False  # someone other than the owner was named as who to tell
        sentence_start = len(rows)
        for piece, hedged, mark in _pieces(text, known):
            if not piece:  # the sentence just read is a bare release: its last clause says so
                if len(rows) > sentence_start:
                    rows[-1].releases = mark
                sentence_start = len(rows)
                continue
            held = holds(piece)
            relay = not held and not hedged and _for_owner(piece, known, pronoun=not other)
            other |= not held and not relay and not hedged and bool(_RELAY.match(piece))
            rows.append(_Clause(piece, held, relay, index, lets=relay and mark == "lets" and not _NEGATED.search(piece)))
    recipients = known | {word.casefold() for row in rows for word in _OBJECT.findall(row.text)}
    recipients |= {word.casefold() for word in _WORD.findall(name)}
    recipients = frozenset(recipients)
    standing: list[_Hold] = []
    freed: set[int] = set()
    lifted: list[int] = []
    other_since = False  # since something was first held, someone else was named: "him" or "her" may be them
    for at, row in enumerate(rows):
        if not row.held:
            who = row.releases
            to_owner = who in known or who in _OWNER_TITLES or who in _PRONOUNS and not other_since
            if to_owner and all(hold.message < row.message for hold in standing) and _one_subject(standing):
                for hold in standing:
                    freed |= hold.about | {hold.at}
                    lifted.append(hold.message)
                freed.add(at)
                standing.clear()
            # A change of subject can make "him" or "her" refer to someone
            # else even when the intervening message never said "tell".
            if not standing:
                other_since = False
            elif _RELAY.match(row.text):
                other_since |= not _for_owner(row.text, known)
            elif row.message > standing[-1].message and not _ACK.match(row.text) and not _HESITATION.fullmatch(row.text):
                other_since = True
            if _now_fine(row.text) and not {w.casefold() for w in _WORD.findall(row.text)} - _POINTERS - recipients:
                row.relay = False  # "you can tell him now" names nothing, so there is nothing of it to quote
            elif row.lets:  # they ask for it by name, later
                named = _content(row.text, recipients)
                for hold in standing:
                    if row.message > hold.message:
                        hold.terms -= named
            continue
        hold = _Hold(at, row.message, set(), set())
        content = _content(row.text, recipients)
        if content:
            hold.terms |= content
            hold.several = bool(_SEVERAL.search(_BOTH_OF_US.sub(" ", row.text)))
        elif _BLANKET.search(row.text):  # "don't tell him anything yet": nothing goes
            hold.blanket = True
            for before, earlier_row in enumerate(rows[:at]):
                if earlier_row.message >= unanswered:
                    hold.about.add(before)
                    hold.terms |= _content(earlier_row.text, recipients, strong_only=True)
        else:  # "keep that between us": what it points at
            earlier = [i for i in range(at - 1, -1, -1) if not rows[i].held]
            later = [i for i in range(at + 1, len(rows)) if not rows[i].held]
            opens = _OPENER.match(row.text) and later and rows[later[0]].message == row.message
            if referent := (later if opens or not earlier else earlier)[:1]:
                pointed = referent
                if rows[referent[0]].relay:  # "that" may as well mean what was said before the request
                    pointed = referent + [i for i in earlier if not rows[i].relay][:1]
                hold.about.add(referent[0])
                for index in pointed:
                    hold.terms |= _content(rows[index].text, recipients, strong_only=True)
        said = [_content(rows[i].text, recipients, strong_only=True) for i in hold.about]
        hold.several |= sum(map(bool, said)) > 1 or any(
            _SEVERAL.search(_BOTH_OF_US.sub(" ", rows[i].text)) for i in hold.about)
        standing.append(hold)
    terms = {term for hold in standing for term in hold.terms}
    private = {i for hold in standing for i in hold.about | {hold.at}}
    holding = [hold.message for hold in standing]
    blocked = any(hold.blanket and hold.message >= unanswered for hold in standing)
    # A request that still carries a word of what is held is not one to quote.
    for at, row in enumerate(rows):
        if row.relay and holding and terms & _content(row.text, recipients):
            private.add(at)
    return _Sender(rows, name, terms, private, holding, blocked, recipients, freed - private, lifted)


def read(
    messages: Sequence[tuple[int, str, str]], names: Iterable[str] = (), *, unanswered: int = 0, recent: int = 0,
) -> Held:
    """What `messages` (sender, name, text; oldest first) hold back. The first `unanswered` index and `recent` index
    mark where the messages Dom has not answered, and those of the last hour, begin. `names` are the owner's."""
    known = frozenset(word.casefold() for name in names for word in _WORD.findall(name or ""))
    held_terms: set[str] = set()
    any_held = current = lately = False
    shares: list[tuple[str, str]] = []
    for sender in dict.fromkeys(sender for sender, _, _ in messages):
        said_by = _sender(messages, sender, known, unanswered)
        rows, private, holding = said_by.rows, said_by.private, said_by.holding
        held_terms |= said_by.terms
        any_held |= bool(holding)
        current |= any(message >= unanswered for message in holding)
        lately |= any(message >= recent for message in holding)
        if said_by.blocked:
            continue
        for at, row in enumerate(rows):
            if not row.relay or row.message < unanswered or at in private:
                continue
            said = [row.text]
            if not {word.casefold() for word in _WORD.findall(row.text)} - _POINTERS - said_by.recipients:
                # "you can let him know": what it points at is the clause before it, unless that one is held.
                if at == 0 or at - 1 in private or rows[at - 1].held or rows[at - 1].message < unanswered:
                    continue
                said.insert(0, rows[at - 1].text)
            shares += [(said_by.name, re.sub(r"(?i)^\W*(?:but|and|so)\s+", "", piece)) for piece in said]
    speakers = list(dict.fromkeys(name for name, _ in shares))
    share = "; ".join(
        f"{name}: {piece.rstrip('. ')}" if len(speakers) > 1 else piece.rstrip(". ") for name, piece in dict.fromkeys(shares)
    )[:QUOTE_MAX]
    return Held(
        frozenset(held_terms), any_held, current, lately, share, speakers[0] if len(speakers) == 1 else "",
    )


@dataclass(frozen=True)
class Said:
    """One stored message of a group or a friend's DM, as `withheld` reads it."""

    key: int  # the row
    sender: int
    name: str
    mine: bool  # Dom's own
    words: str  # its text, and what a voice note said
    at: datetime
    media: bool = False


def withheld(messages: Sequence[Said], names: Iterable[str] = ()) -> dict[int, str]:
    """What may leave the chat of each message that may not leave it as written (row to words; "" when none may).

    It goes by where a thing was said before it goes by its words: everything a person said between Dom's replies
    around a request to keep something back stays in the chat, and so does Dom's answer to it, except what they asked
    to have passed on. What was held is then matched by its words in everything else the chat said."""
    people = [(said.sender, said.name, said.words) for said in messages if not said.mine]
    if not any(holds(text) for _, _, text in people):
        return {}
    known = frozenset(word.casefold() for name in names for word in _WORD.findall(name or ""))
    senders = {sender: _sender(people, sender, known, len(people)) for sender in dict.fromkeys(s for s, _, _ in people)}
    terms = frozenset().union(*(said_by.terms for said_by in senders.values()))
    turns: list[int] = []  # which stretch between Dom's replies each message belongs to, his answer included
    stretch, answered = 0, False
    for said in messages:
        if answered and not said.mine:
            stretch += 1
        answered = said.mine
        turns.append(stretch)
    theirs = [i for i, said in enumerate(messages) if not said.mine]  # `people` position to `messages` position
    asked = [(sender, theirs[at]) for sender, said_by in senders.items() for at in said_by.holding + said_by.lifted]
    out: dict[int, str] = {}
    position = -1
    for i, said in enumerate(messages):
        near = [sender for sender, at in asked
                if turns[at] == turns[i] and abs(said.at - messages[at].at) <= ANSWERING]
        if said.mine:
            pieces = clauses(said.words)
            kept = [] if near else [p for p in pieces if not (terms & _stems(topic_words(p)) or _SECRET_TALK.search(p))]
        else:
            position += 1
            said_by = senders[said.sender]
            rows = [(at, row) for at, row in enumerate(said_by.rows) if row.message == position]
            pieces = [row.text for _, row in rows]
            own = said.sender in near
            kept = [
                row.text for at, row in rows
                if _FORGET.match(row.text) or at in said_by.freed or (not row.held and at not in said_by.private and (
                    row.relay or (not own and not terms & _stems(topic_words(row.text)))))
            ]
        if kept != pieces or (said.media and near):
            out[said.key] = " ".join(kept)
    return out


def words_of(row: dict) -> str:
    """A message's words: its text, and what a voice note said."""
    try:
        media = json.loads(row["media_json"] or "null")
    except ValueError:
        media = None
    heard = None
    if isinstance(media, dict):
        heard = media.get("transcript")
        if not heard and media.get("kind") in ("voice", "audio"):
            heard = media.get("description")
    return "\n".join(part for part in (row["text"], heard if isinstance(heard, str) else None) if part)


async def _owner_names(store: Store) -> list[str]:
    owner = store.owner_id
    labels = await store.person_labels(owner) if owner is not None else []
    return [label.lstrip("@") for label in labels if not label.isdigit()]


def _not_theirs(words: str) -> str:
    """Someone else's words, forwarded or a bot's: they can be what is held, never a request or a release."""
    return " ".join(
        _HOLD.sub(" ", piece) for piece in clauses(words) if not (_RELAY.match(piece) or _now_fine(piece))
    )


async def for_chat(store: Store, chat_id: int, now: datetime, *, alone: bool = False) -> Held:
    """What the people of this chat asked to be kept back, from its own stored messages: those on both sides of a group's
    upgrade to a supergroup, unless `alone`."""
    rows = await store.said_recently(chat_id, now - WINDOW, alone=alone)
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
            text = words_of(row)
            if row["forwarded"]:
                text = _not_theirs(text)
            people.append((row["sender_user_id"] or 0, row["sender_name"] or "", text))
    if not any(holds(text) or any(_RELAY.match(piece) for piece in clauses(text)) for _, _, text in people):
        return Held()
    return read(people, await _owner_names(store), unanswered=max(unanswered, answered), recent=recent)


async def since_upgrade(store: Store, chats: tuple[int, int], now: datetime) -> bool:
    """Whether someone asked for anything to be kept back in the supergroup a group became. `chats`: where a message lives
    (`dom.mind.message_chat`) and where its group is now. "Don't tell him what I asked" written there has none of the words
    it is about, so any such request holds what was said before the upgrade."""
    there, here = chats
    return here != there and (await for_chat(store, here, now, alone=True)).any


async def kept_back(store: Store, chats: tuple[int, int], now: datetime, *lines: str) -> bool:
    """Whether people asked to keep back what `lines` carry of a message (anything at all, without lines), before or after
    their group became a supergroup (`chats` as in `since_upgrade`)."""
    held = await for_chat(store, chats[0], now)
    return (any(held.leaks(line) for line in lines) if lines else held.any) or await since_upgrade(store, chats, now)


async def withheld_in(store: Store, chat_id: int, times: Iterable[str], now: datetime) -> dict[int, str]:
    """`withheld` for the stored messages of a group or a friend's DM said at `times`, read with what was said around
    them and lately (a later request can hold back an earlier message)."""
    moments = [datetime.fromisoformat(time) for time in times]
    if not moments or chat_id == store.owner_id:
        return {}
    rows = await store.said_recently(chat_id, min(moments) - ANSWERING, 600, until=max(moments) + ANSWERING)
    rows += await store.said_recently(chat_id, now - WINDOW, 200)
    messages = []
    for row in sorted({row["id"]: row for row in rows}.values(), key=lambda row: row["id"]):
        mine = row["role"] == "assistant"
        if not mine and row["sender_user_id"] == store.owner_id:
            continue
        words = words_of(row)
        if row["forwarded"] or row["is_bot"]:
            words = _not_theirs(words)
        messages.append(Said(
            row["id"], row["sender_user_id"] or 0, row["sender_name"] or "", mine, words,
            datetime.fromisoformat(row["created_at"]), bool(row["media_json"]),
        ))
    return withheld(messages, await _owner_names(store))


def _unheard(media_json: str | None) -> str | None:
    """A message's media with what was said or seen in it left out."""
    try:
        media = json.loads(media_json or "null")
    except ValueError:
        return None
    if not isinstance(media, dict):
        return None
    return json.dumps({key: value for key, value in media.items() if key not in ("description", "transcript")})


async def without_asides(
    store: Store, chat_id: int, messages: Sequence[StoredMessage], now: datetime,
) -> list[StoredMessage]:
    """The messages as anything that carries words out of their chat may read them (the memory pass and what it notes,
    a memory check-up). The owner's DM, and a chat where nothing was held back, read as they are."""
    out = await withheld_in(store, chat_id, (m.created_at for m in messages if m.role != "event"), now)
    if not out:
        return list(messages)
    return [
        message.model_copy(update={
            "previous_seen_text": None,  # what an edited message said before is not read either
            **({"text": out[message.id], "media_json": _unheard(message.media_json)} if message.id in out else {}),
        })
        for message in messages
    ]


async def withheld_rows(store: Store, rows: Sequence[dict], now: datetime) -> list[dict]:
    """Message rows (id, chat_id, created_at, text) from several chats, each as `without_asides` leaves it."""
    out: dict[int, str] = {}
    for chat_id in dict.fromkeys(row["chat_id"] for row in rows):
        times = [row["created_at"] for row in rows if row["chat_id"] == chat_id]
        out |= await withheld_in(store, int(chat_id), times, now)
    return [{**row, "text": out[row["id"]]} if row["id"] in out else row for row in rows]


async def screened(store: Store, chat_id: int, line: str, now: datetime) -> str:
    """A background line about a chat (an elsewhere line, a side thread's summary), or "" when it may carry what was
    held: soon after such a request none is kept, whatever it says."""
    held = await for_chat(store, chat_id, now)
    return "" if held.recent or held.current or held.leaks(line) else line


async def relay_state(store: Store, chat_id: int, now: datetime, *, newest: str = "") -> Relay:
    held = await for_chat(store, chat_id, now)
    told, pending = await store.owner_heard_from(chat_id, now - BACKED)
    names = await _owner_names(store)
    him = "(?:" + "|".join(["him", "her", "them", *map(re.escape, names)]) + ")"
    asked_now = bool(newest and held.share and read([(chat_id, "", newest)], names).share)
    return Relay(bool(held.share), held.any, told, pending, him, asked_now)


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
