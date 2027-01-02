"""The line format of Dom's notes: source tags, core (pinned) marks and dated facts.

A note is a Markdown bullet list. A line carries metadata groups in braces, normally at its end, which people can
read and edit. A group anywhere in a line counts as that line's tag, and is always stripped before a model sees it:

    - Works as a nurse (as of 2026-11) {chat -100123}
    - Hates surprises {any}
    - Plans a trip to Japan (until 2027-04-30) {chat -100123} {core dom 2026-11-25: she talks about it all the time}
    - Loves tea {core owner 2026-11-25}

* `{chat <id>}`: told in that chat; shown only there. `{any}`: general and non-sensitive, shown in any chat the
  person is in. No source group (older lines, or lines the owner typed): counts as `{any}`.
* `{core owner DATE}` or `{core dom DATE: why}`: a core memory (pinned). It never fades, is never summarised away,
  and the memory pass never rewrites or drops it. Only Dom can unpin his own; the owner's stay until the owner
  changes them.
* `(as of YYYY-MM)` and `(until YYYY-MM-DD)` are plain text in the line. Code moves a line whose `until` date has
  passed into the `<file>.former.md` sibling.
* A place, project or goal note's former file is also its archive: when the note needs room for a new line, its oldest
  lines move there whole, tags included, marked `archived` (`dom.home.make_room`), and search still finds them.

Tags are metadata: they never count toward a file's size limit, and the prompt builder strips them before the model
sees a note. Filtering by source happens here, in code; no prompt text is trusted to keep a fact in its chat.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date

ENTITY_KINDS = ("person", "place", "project", "goal")
_ENTITY_KEY = r"[a-z0-9][a-z0-9-]{0,63}"
_ENTITY = rf"(?:person:\d+|(?:place|project|goal):{_ENTITY_KEY})"
_ENTITY_META = rf"\{{entities ({_ENTITY}(?:\|{_ENTITY})*)\}}"
_META = rf"(?:\{{(?:any|chat -?\d+|core (?:owner|dom) \d{{4}}-\d{{2}}-\d{{2}}(?::[^{{}}\n]*)?)\}}|{_ENTITY_META})"
_ANY_META = re.compile(rf"(?:(?<![ \t])[ \t]+)?{_META}")  # a long run of spaces is tried once, not from each of them
_ENTITY_TAG = re.compile(rf"[ \t]*{_ENTITY_META}")
_ONE_META = re.compile(r"\{(any|chat -?\d+|core (owner|dom) (\d{4}-\d{2}-\d{2})(?::([^{}\n]*))?)\}")
_ONE_ENTITY_META = re.compile(_ENTITY_META)
_UNTIL = re.compile(r"\(until (\d{4})-(\d{2})-(\d{2})\)")
_AS_OF = re.compile(r"\(as of [^)]*\)", re.IGNORECASE)
_OTHER_MONTH = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|jun(?:e)?|jul(?:y)?"
    r"|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
_MONTH = rf"(?:{_OTHER_MONTH}|may)"
# In "5 may" and "in may", a date can end the phrase or take a year or a modifier. Adverbial phrases
# such as "may in fact come" use the modal even when they start with the same preposition as a date modifier.
_MONTH_WITHOUT_FOLLOWING_DAY = (
    rf"(?:{_OTHER_MONTH}|(?-i:May)|may(?!\s+(?:in\s+(?:fact|practice|principle)|by\s+(?:then|now)|for\s+all)\b)"
    r"(?=\s*(?:$|[,.;:)!?]|\d|(?:at|by|for|from|in|on|to|until|with)\b)))"
)
_DAY = r"(?:0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?"
CALENDAR_DATE_PATTERN = (
    rf"\b(?:\d{{4}}-\d{{2}}-\d{{2}}|{_DAY}\s+(?:of\s+)?{_MONTH_WITHOUT_FOLLOWING_DAY}|{_MONTH}\.?\s+{_DAY}"
    rf"|(?:in|by|until|till|since|before|after|early|mid|late)\s+{_MONTH_WITHOUT_FOLLOWING_DAY})\b"
)
_PLAN_DATE = re.compile(CALENDAR_DATE_PATTERN, re.IGNORECASE)
CALENDAR_DAY_PATTERN = (
    r"(?:today|tonight|tomorrow|tmr|mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs?(?:day)?)?|"
    r"fri(?:day)?|sat(?:urday)?|sun(?:day)?)"
)
CLOCK_HOUR_PATTERN = r"(?:[01]?\d|2[0-3])"
CLOCK_TIME_PATTERN = rf"(?:{CLOCK_HOUR_PATTERN}:[0-5]\d(?:[ \t]*[ap]\.?m\.?)?|(?:0?[1-9]|1[0-2])[ \t]*[ap]\.?m\.?)"
RELATIVE_TIME_PATTERN = (
    r"(?:in[ \t]+(?:(?:[\w-]+[ \t]+){1,4}(?:seconds?|mins?|minutes?|hrs?|hours?|days?|weeks?|months?|years?)|a[ \t]+bit)"
    r"|(?:this|next)[ \t]+(?:morning|afternoon|evening|weekend|week|month|year))"
)
BULLET = re.compile(r"^[ \t]*[-*][ \t]+")  # a note line's bullet mark
_BULLET_MARK = re.compile(r"^[ \t]*[-*](?:[ \t]+|$)")
_BULLETS = re.compile(r"^[ \t]*(?:[-*][ \t]+)+")
_FORMER_MARK = re.compile(r"[ \t]*\[former (\d{4}-\d{2}-\d{2}): ([^\]\n]*)\][ \t]*$")

ANY = "any"
ARCHIVED = "archived"  # the former-file reason of a line moved to a note's archive to make room (not superseded)
# Place, project and goal notes: an untagged line in one is the owner's, and only `{any}` shares it with other chats.
ENTITY_NOTE = re.compile(r"memory/(?:places|projects|goals)/[^/]+\.md")


@dataclass(frozen=True)
class Core:
    by: str  # "owner" or "dom"
    day: str  # YYYY-MM-DD
    why: str = ""


@dataclass(frozen=True)
class Line:
    body: str  # the line without its trailing metadata
    source: str | None = None  # "any", a chat id as text, or None when untagged
    core: Core | None = None
    entities: tuple[str, ...] = ()  # compact kind:key references, in stable order


def parse_line(line: str) -> Line:
    """A line split into its text and its metadata. A group counts wherever it stands, so a tag typed mid-line
    (`- Secret {chat -1001} (confirmed)`) still keeps the line in its chat and never reaches a model."""
    source, core = None, None
    for part in _ONE_META.finditer(line):
        text = part.group(1)
        if text.startswith("core"):
            core = Core(part.group(2), part.group(3), (part.group(4) or "").strip())
        else:
            source = ANY if text == ANY else text.split(" ", 1)[1]
    entities = tuple(dict.fromkeys(
        entity for group in _ONE_ENTITY_META.finditer(line) for entity in group.group(1).split("|")
    ))
    return Line(_ANY_META.sub("", line).rstrip(), source, core, entities)


def strip_meta(text: str) -> str:
    """`text` without any metadata group (the rest of the line is kept as it is)."""
    return _ANY_META.sub("", text)


def strip_entities(text: str) -> str:
    """`text` without its `{entities ...}` tags (the links to people, places, projects and goals): bookkeeping an
    approval card leaves out. The other tags stay; they say who sees a line."""
    return _ENTITY_TAG.sub("", text)


def blank_body(line: str) -> bool:
    """A bullet with nothing after its mark and its tags: not a fact."""
    return not _BULLET_MARK.sub("", parse_line(line).body).strip()


def format_line(line: Line) -> str:
    out = line.body
    if line.source is not None:
        out += " {any}" if line.source == ANY else f" {{chat {line.source}}}"
    if line.entities:
        out += f" {{entities {'|'.join(normalize_entities(line.entities))}}}"
    if line.core is not None:
        why = f": {_clean_why(line.core.why)}" if line.core.why else ""
        out += f" {{core {line.core.by} {line.core.day}{why}}}"
    return out


def normalize_entities(values: object) -> tuple[str, ...]:
    """Validated, de-duplicated ``kind:key`` references. Invalid model output is ignored, never written."""
    if not isinstance(values, (list, tuple)):
        return ()
    found = []
    for value in values:
        if isinstance(value, str) and re.fullmatch(_ENTITY, value.strip().lower()):
            found.append(value.strip().lower())
    return tuple(dict.fromkeys(found))


def _clean_why(why: str) -> str:
    return " ".join(why.replace("{", "(").replace("}", ")").split())[:160]


def is_bullet(line: str) -> bool:
    return bool(BULLET.match(line))


def strip_tags(text: str) -> str:
    """The text as the model reads it: no source or core marks."""
    return "\n".join(parse_line(line).body for line in text.split("\n"))


def visible_len(text: str) -> int:
    """Length that counts toward a size limit: tags are metadata and are free (D18)."""
    return len(strip_tags(text))


def limit_to_chat(text: str, chat_id: int | str | None, *, owner_untagged: bool = False) -> str:
    """The lines of a note that belong in one chat, tags kept: untagged, `{any}`, or tagged to that chat.
    `chat_id=None` is the shared context (MEMORY.md), where no chat-tagged line belongs. `owner_untagged` is for a
    place, project or goal note read outside the owner's DM: its untagged lines are the owner's and are left out."""
    shared = (ANY,) if owner_untagged else (None, ANY)
    return "\n".join(
        raw for raw in text.split("\n")
        if (source := parse_line(raw).source) in shared or source == str(chat_id)
    )


def file_in_chat(rel: str, text: str, chat_id: int | str | None) -> str:
    """A note file's lines that belong in one chat other than the owner's DM, tags kept. In a place, project or goal
    note an untagged line is the owner's, so only `{any}` and this chat's lines pass."""
    return limit_to_chat(text, chat_id, owner_untagged=ENTITY_NOTE.fullmatch(rel) is not None)


def for_chat(text: str, chat_id: int | str | None, *, everything: bool = False) -> str:
    """A note as one chat's prompt shows it: lines tagged to another chat dropped, tags stripped. `everything` is
    for the owner's DM, which may read every line of the public notes."""
    return strip_tags(text if everything else limit_to_chat(text, chat_id))


def chat_tagged(text: str) -> bool:
    return any(parse_line(raw).source not in (None, ANY) for raw in text.split("\n"))


def expired_until(line: str, today: date) -> bool:
    match = _UNTIL.search(parse_line(line).body)
    if match is None:
        return False
    try:
        return date(*map(int, match.groups())) < today
    except ValueError:
        return False


def dated_plan(raw: str) -> bool:
    """Whether a bullet records a date. A freshness stamp ("(as of …)") or an end date ("(until …)") alone does not
    date a plan."""
    return is_bullet(raw) and bool(_PLAN_DATE.search(_UNTIL.sub("", _AS_OF.sub("", parse_line(raw).body))))


def former_rel(rel: str) -> str:
    """`memory/people/7.md` -> `memory/people/7.former.md`."""
    return rel.removesuffix(".md") + ".former.md"


def is_former(rel: str) -> bool:
    return rel.endswith(".former.md")


def live_rel(rel: str) -> str:
    """`memory/places/home.former.md` -> `memory/places/home.md`; any other path as it is."""
    return rel.removesuffix(".former.md") + ".md" if is_former(rel) else rel


def pending_rel(rel: str) -> str:
    """`memory/places/home.md` -> `memory/places/home.pending.json`: a note change that touches its former file too,
    written down before either file changes so a crash midway is finished (`dom.home.Home`), never half done."""
    return rel.removesuffix(".md") + ".pending.json"


UNSETTLED = ".unsettled-"  # in a set-aside change record's name: the note needs the owner's look (`dom.home.Home`)
SETTLED = ".settled-"  # the same record once the owner saved the note on the dashboard: kept, no longer a flag
KEPT = "kept from an interrupted change"  # the former-file reason of a line recovery kept rather than lose


def unsettled_rel(rel: str, stamp: str) -> str:
    """`memory/places/home.md` -> `memory/places/home.unsettled-<stamp>.json`: a change record recovery could not be
    sure of, set aside. While one is there the note waits for the owner's look (`dom.home.Home.needs_look`)."""
    return rel.removesuffix(".md") + f"{UNSETTLED}{stamp}.json"


def former_line(raw: str, today: date, reason: str) -> str:
    return f"{raw.rstrip()} [former {today.isoformat()}: {reason}]"


def parse_former(raw: str) -> tuple[str, str, str] | None:
    """A former file's line split into the line as the note held it, the day it left and why; None for any other."""
    match = _FORMER_MARK.search(raw)
    if match is None:
        return None
    return raw[:match.start()], match.group(1), match.group(2)


def fact_text(raw: str) -> str:
    """A line's words alone: no bullet and no tags."""
    return _BULLETS.sub("", strip_tags(raw)).strip()


# Words that name no particular fact: grammar, and the everyday words of talking to Dom about his notes.
_FILLER = frozenset("""
    a about after again all also am an and any are as at be because been being but by can could did do does dom for from
    get go got had has have he her here hers him his how i if in into is it its just know like likes may me might more
    most much must my need new note notes now of off old on once only or other our out over owner please pls
    really remember save she should so some still such than that the their them then there these they thing this those
    to too up user very want wants was we were what when where which while who why will with would yes you your today
    tonight tomorrow day week month year time
""".split())
# Words too ordinary for one of them alone to say two texts are about the same thing (`same_topic`), in the form
# `topic_words` gives them.
_COMMON = frozenset("""
    no not never none nothing maybe sure ok okay yeah well good bad great nice fine cool love loved hate hated
    go going gone went come coming came make making made take taking took see seeing saw say saying said tell told
    think thinking thought feel feeling felt look looking use using used give giving gave keep keeping kept put
    start started stop stopped try trying tried find found let done doe don't can't won't isn't didn't doesn't
    i'm i've i'll it's that's lot bit way back down around every always usually sometimes often actually pretty
    same next first last later soon already yet even both few many one two three something anything everything
    someone anyone everyone people morning afternoon evening night weekend yesterday monday tuesday wednesday
    thursday friday saturday sunday january february march april june july august september october november
    december forget remove delete drop
    今天 明天 昨天 现在 已经 什么 怎么 因为 所以 但是 可以 没有 不是 喜欢 知道 觉得 时候 今日 明日 昨日
""".split())
_TOPIC_WORD = re.compile(r"[^\W_]+(?:['\u2019][^\W_]+)*")
# Chinese and Japanese put no spaces between words, so a run of their characters is read as overlapping pairs.
_CJK_RUN = re.compile("([\u3005\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f\U00020000-\U0003ffff]+)")
_CJK_GRAMMAR = frozenset("的了是我你他她它在就也都很吗呢啊吧哦和与这那个们")
_HIRAGANA = re.compile("[\u3040-\u309f]+")


def topic_words(text: str, *, fold_plurals: bool = True) -> frozenset[str]:
    """The words that say what a line or a message is about: no tags, date stamps or filler, possessives folded,
    Chinese and Japanese as pairs of characters. Index queries need the original plural spelling."""
    found = set()
    for token in _TOPIC_WORD.findall(_UNTIL.sub("", _AS_OF.sub("", fact_text(text))).casefold()):
        for index, word in enumerate(_CJK_RUN.split(token.replace("\u2019", "'").removesuffix("'s"))):
            if index % 2:  # a Chinese or Japanese run
                found.update(word[at:at + 2] for at in range(max(len(word) - 1, 1)))
            elif len(word) >= 2 and word not in _FILLER:
                plural = fold_plurals and len(word) > 3 and word.endswith("s") and not word.endswith("ss")
                found.add(word[:-1] if plural else word)
    return frozenset(found)


def shared_words(words: frozenset[str], others: frozenset[str]) -> frozenset[str]:
    """The topic words two texts share, leaving out pairs of Chinese or Japanese characters that are only grammar."""
    return frozenset(w for w in words & others if not (set(w) <= _CJK_GRAMMAR or _HIRAGANA.fullmatch(w)))


def everyday(word: str) -> bool:
    """Whether a topic word is too ordinary to say what a text is about alone: an everyday word, a number or grammar."""
    return word in _COMMON or word.isdigit() or bool(set(word) & _CJK_GRAMMAR)


def cjk_pair(word: str) -> bool:
    """Whether a topic word is a pair of Chinese or Japanese characters (`topic_words`)."""
    return bool(_CJK_RUN.fullmatch(word))


def same_topic(words: frozenset[str], others: frozenset[str]) -> bool:
    """Whether two texts' topic words say they are about the same thing: two words in common, or one that is not an
    everyday word or a number."""
    shared = shared_words(words, others)
    return len(shared) >= 2 or any(not everyday(w) for w in shared)


def seen_key(rel: str, body: str) -> str:
    """The key of a line's first-seen day in the memory doctor's record: its note and its words (`fact_text`)."""
    return hashlib.sha256(f"{rel}\x00{body}".encode()).hexdigest()[:24]


def retag(text: str, old_chat: str, new_chat: str) -> str:
    """Point lines tagged to `old_chat` at `new_chat` (a group that migrated to a supergroup)."""
    return text.replace(f"{{chat {old_chat}}}", f"{{chat {new_chat}}}")
