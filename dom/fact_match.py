"""Whether a note line carries a fact, by content: the second judge the import organizer asks before it lets a fact
leave its queue (the first is the organizer model itself), and the estimate `dom memory requeue-import` prints.

A text becomes tokens of five kinds, each with the flags of the clause it stands in:

- **content words**: its words without stop words, lightly stemmed ("hiking" and "hike" are one word);
- **predicates**: the verbs that make a fact what it is (lives, works, likes, loves, hates, prefers, enjoys, wants,
  has, owns, uses, studies, allergic), so "Lives in London" and "Works in London" are different facts;
- **fixed tokens**: dates (day and month together, as `@d12-05`), months (`@m12`), years, times (`@t19:00`, from
  "7pm" or "19:00") and numbers, each matched whole: "may" is May only next to a day or a year;
- **people**: person words (mother, dad, sister, friend…) and the names used as a person (possessive, the subject of
  a line, after a person word or "with"); **names** are the capitalised words, which never match by prefix;
- **flags**: a negation (not, never, doesn't…) marks the rest of its clause, and a frequency word (rarely, hardly…)
  the whole of it; a change (used to, stopped, quit, ex-, former, until, no longer, left, sold, cancelled…) or a
  simple past (lived, was, had, played…; not after "has"/"have", nor "was born") marks its whole clause; a wish
  (wants to, hopes to, would love to) has its own flag; and a contrast ("over" after a preference, "than", "rather",
  "instead") marks the rest of it. A clause ends at . ; ! ? ( ) or "but", "although", "though", "whereas", "however",
  and at a comma or "and" that opens a new verb ("Lives in Singapore, moved there in 2020" is two clauses).

A line carries a fact when it holds at least CARRIES of the fact's content words and fixed tokens, each with the same
flags, and nothing in it contradicts the fact: every fixed token, name and person of the fact is there, the line adds
no person the fact lacks, and the two agree on predicates (a line with predicates has every one of the fact's; a line
without any carries a fact with a positive or neutral one, "Coffee: black" for "Prefers black coffee", but never one
with a negative one such as "hates" or "allergic", nor the other way round). When a line breaks up a clause or comma
unit and pairs part of it with a value from another unit or an extra date, time or number, the line goes to Jev instead.

This is a heuristic over words, not an understanding of the sentence, and it has gaps both ways. On the safe side a
synonym ("Fond of tea" for "Likes tea") or an unusual phrasing leaves the fact queued or sends it to the owner. On the
other side some opposite lines still read as the same fact: one with no verb of its own ("Thai food upsets him" for
"Likes Thai food"), a person named mid-line without a cue, a modifier such as "late wife" or "sister-in-law", and
some changes written as plain verbs ("Stopped using Android" for "Switched to Android"). That is why the check is
never the only judge: a fact leaves the queue only when the organizer model ties a line to it (or names it as known)
and the second judge agrees, and the owner decides every disagreement. The second judge (`dom.fact_judge`) takes this
check's "carries" as a yes, and a line below RELATED or one that `contradicts` the fact (another date, time, number,
name or person where the fact has one) as a no, and asks Jev about everything between.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

# A line carries a fact when it holds at least 70% of the fact's content words and fixed tokens (and nothing in it
# contradicts the fact, see above). Losing a fact is worse than trying it again: a false "carries" can drop an approved
# fact, while a false "doesn't" only leaves it queued (retried, held for the owner, or shown on the Memory page). So a
# fact of one, two or three such tokens needs all of them, and a longer one may lose under a third of its words to
# rewording ("Reads mysteries every night" for "Reads mysteries at night" passes; "Plays tennis on Sundays" for
# "Plays chess on Sundays" holds 2 of 3 and fails).
CARRIES = 0.7
# Below CARRIES but at or above PARTLY the line holds part of the fact (some of its words survived a rewrite); below
# PARTLY nothing of it is there. A contradiction (a missing date or name, an extra person, another predicate) caps a
# line at PARTLY. Only `dom memory requeue-import` tells these two apart.
PARTLY = 0.4
# Below RELATED the line shares too little of the fact to state it, so it is refused without asking anyone. Between
# RELATED and CARRIES the organizer's second judge asks Jev (`dom.fact_judge`): a reworded line keeps some words.
RELATED = 0.25

_MONTHS = {
    name: number
    for number, names in enumerate((
        ("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"), ("may",), ("june", "jun"),
        ("july", "jul"), ("august", "aug"), ("september", "sep", "sept"), ("october", "oct"), ("november", "nov"),
        ("december", "dec"),
    ), 1)
    for name in names
}
# Month names that are a month on their own, wherever they stand. "may" (the modal) and the short forms ("mar",
# "dec") are a month only next to a day or a year, where the date patterns below read them.
_MONTH_WORDS = {name: number for name, number in _MONTHS.items() if len(name) > 4 or name == "june" or name == "july"}
_ABBREV_MONTHS = frozenset(_MONTHS) - {
    "january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
    "december",
}
_MONTH = "(?:" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + ")"
_SCAN = re.compile(
    rf"(?P<iso>\b(?P<iy>\d{{4}})-(?P<im>\d{{1,2}})-(?P<id>\d{{1,2}})(?:[T ](?P<ih>\d{{1,2}}):(?P<imin>\d{{2}}))?)"
    rf"|(?P<dm>\b(?P<dmd>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<dmm>{_MONTH})\b\.?(?:,?\s+(?P<dmy>\d{{4}})\b)?)"
    rf"|(?P<md>\b(?P<mdm>{_MONTH})\.?\s+(?P<mdd>\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+(?P<mdy>\d{{4}})\b)?)"
    rf"|(?P<my>\b(?P<mym>{_MONTH})\.?\s+(?P<myy>\d{{4}})\b)"
    r"|(?P<clock>\b(?P<ch>\d{1,2})(?::(?P<cm>\d{2}))?\s*(?P<ap>[ap])\.?m\b\.?|\b(?P<ch24>\d{1,2}):(?P<cm24>\d{2})\b)"
    r"|(?P<word>[^\W\d_]+(?:['’][^\W\d_]+)?)"
    r"|(?P<num>\d+)"
    r"|(?P<end>[.;!?()]+)"
    r"|(?P<comma>,)"
    r"|(?P<colon>:)",
    re.IGNORECASE,
)
_APOSTROPHES = re.compile(r"['’]")

_NEGATIONS = frozenset({
    "not", "no", "never", "nor", "neither", "without", "cannot", "dont", "doesnt", "didnt", "isnt", "arent", "wasnt",
    "werent", "cant", "couldnt", "wont", "wouldnt", "shouldnt", "havent", "hasnt", "hadnt",
    # Frequency words that mostly deny: "Rarely eats breakfast" is not "Eats breakfast".
    "rarely", "barely", "hardly", "seldom", "scarcely",
})
# A change marker says the fact was true and no longer is (or is true only until a time). Two-word ones are given by
# their first word and the word that must follow it.
_CHANGES = frozenset({
    "stopped", "stop", "stops", "quit", "quits", "quitting", "ex", "former", "formerly", "previously", "until", "till",
    "anymore", "retired",
    # Verbs that end or turn down what the fact says ("Left Google", "Sold the car", "Cancelled the 5 December
    # appointment"). Wishes have their own flag (_WISHES below).
    "left", "sold", "cancelled", "canceled", "cancels", "dropped", "switched", "rejected", "declined", "outgrew",
    "avoid", "avoids", "avoided", "avoiding", "skip", "skips", "skipped", "skipping",
})
# A wish is not the fact itself ("Wants to be a nurse" is not "Is a nurse"; "Wants to visit Japan" is not "Visited
# Japan"): its own flag, so it differs from both a plain fact and a change. "want to" and "would love/like to" too.
_WISHES = frozenset({"wish", "wishes", "wished", "hope", "hopes", "hoped", "hoping", "aspire", "aspires", "dreams"})
_WISH_PAIRS = {"want": "to", "wants": "to", "wanted": "to", "would": ("love", "like")}
# A predicate's simple past ("Lived in Berlin") is a change against its present ("Lives in Berlin"), unless it follows
# "has" or "have" ("Has lived in Berlin since 2019" is still true).
_PAST = frozenset({
    "lived", "worked", "liked", "loved", "enjoyed", "preferred", "adored", "hated", "disliked", "detested", "loathed",
    "wanted", "owned", "studied", "was", "were", "had", "played", "moved", "visited", "attended", "went", "dated",
})
_CHANGE_PAIRS = {"used": "to", "no": "longer", "gave": "up", "given": "up", "give": "up"}
_CONTRASTS = frozenset({"than", "rather", "instead", "versus", "vs"})
_BREAKS = frozenset({"but", "although", "though", "whereas", "however"})
_PREDICATES = {
    surface: canonical
    for canonical, surfaces in {
        "live": ("live", "lives", "lived", "living"),
        "work": ("work", "works", "worked", "working"),
        "like": ("like", "likes", "liked", "liking"),
        "love": ("love", "loves", "loved", "loving"),
        "enjoy": ("enjoy", "enjoys", "enjoyed", "enjoying"),
        "prefer": ("prefer", "prefers", "preferred", "preferring"),
        "adore": ("adore", "adores", "adored"),
        "hate": ("hate", "hates", "hated", "hating"),
        "dislike": ("dislike", "dislikes", "disliked"),
        "detest": ("detest", "detests", "detested"),
        "loathe": ("loathe", "loathes", "loathed"),
        "want": ("want", "wants", "wanted", "wanting"),
        "have": ("has", "have", "had", "having"),
        "own": ("owns", "owned", "owning"),
        "use": ("use", "uses", "used", "using"),
        "study": ("study", "studies", "studied", "studying"),
        "allergic": ("allergic", "allergy", "allergies"),
    }.items()
    for surface in surfaces
}
# Words that open a clause of their own after a comma or "and": "Lives in Singapore, moved there in 2020" holds two
# facts, and the past of the second doesn't mark the first.
# A bare verb ("…and work at Google") continues the clause before it, so "Used to live in Berlin and work at Google"
# keeps its change on both; only an inflected one opens a new clause.
_VERB_STARTS = (frozenset(surface for surface, canonical in _PREDICATES.items() if surface not in (canonical, "have"))
                | _PAST | _NEGATIONS | _CHANGES | _WISHES
                | frozenset({"is", "are", "has", "used", "no", "would", "went", "got", "became"}))
_PREFERENCES = frozenset({"like", "love", "enjoy", "prefer", "adore"})  # after one, "over" is a contrast
_NEGATIVE = frozenset({"hate", "dislike", "detest", "loathe", "allergic"})
_RELATIONS = (
    "sister", "brother", "sibling", "wife", "husband", "partner", "spouse", "son", "daughter", "baby", "parent",
    "friend", "boyfriend", "girlfriend", "fiance", "fiancee", "cousin", "aunt", "uncle", "niece", "nephew", "boss",
    "colleague", "coworker", "roommate", "flatmate", "housemate", "stepmother", "stepfather", "stepson", "stepdaughter",
)
_PEOPLE = {
    surface: canonical
    for canonical, surfaces in {
        "mother": ("mother", "mothers", "mom", "moms", "mum", "mums", "mama", "mommy", "mummy"),
        "father": ("father", "fathers", "dad", "dads", "daddy", "papa"),
        "child": ("child", "children", "kid", "kids"),
        "grandmother": ("grandmother", "grandma", "granny", "gran", "nan", "nana"),
        "grandfather": ("grandfather", "grandpa", "grandad", "granddad"),
        "neighbour": ("neighbour", "neighbor", "neighbours", "neighbors"),
        **{word: (word, word + ("es" if word.endswith("s") else "s")) for word in _RELATIONS},
    }.items()
    for surface in surfaces
}
# "has" before another verb ("has lived", "has been", "had to") is an auxiliary, not the predicate "have".
_AUXILIARY_AFTER = frozenset({"been", "got", "to", "never", "always", "just", "also", "already", "since"})
_STOP = frozenset({
    "a", "about", "after", "again", "all", "also", "always", "am", "an", "and", "any", "are", "around", "as", "at",
    "be", "because", "been", "being", "both", "by", "called", "can", "could", "currently", "did", "do", "does",
    "during", "each", "etc", "every", "for", "from", "generally", "get", "gets", "go", "goes", "going", "got", "he",
    "her", "here", "hers", "him", "his", "how", "i", "im", "ive", "id", "if", "in", "into", "is", "it", "its", "just",
    "keeps", "may", "me", "might", "mine", "more", "most", "much", "must", "my", "myself", "named", "now", "of",
    "often", "on", "once", "one", "only", "or", "other", "our", "ours", "out", "over", "own", "owner", "really", "s", "shall",
    "she", "should", "so", "some", "sometimes", "still", "such", "that", "the", "their", "them", "then", "there",
    "these", "they", "this", "those", "to", "too", "typically", "up", "usually", "very", "was", "we", "were", "weve", "what",
    "when", "where", "which", "while", "who", "whom", "why", "will", "with", "would", "you", "your", "user",
})
# Directional or relational prepositions in _STOP that separate swapped roles ("from Porto to Lisbon", "route to the
# harbour from the airport", "walk after dinner") without firing on label/modifier rewordings ("Coffee: black").
_ORDER_PIVOTS = frozenset({"after", "by", "for", "from", "into", "of", "over", "to", "with"})
_OWNER_TOKEN = "=owner"
_OWNER_WORDS = frozenset({"i", "im", "ive", "id", "me", "my", "mine", "myself", "we", "weve", "our", "ours", "us"})
_WEEKDAYS = frozenset({"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"})
_MOTION_VERBS = frozenset({"cycle", "drive", "fly", "jog", "move", "ride", "run", "sail", "swim", "travel", "walk"})
_PLACE_ACTIVITIES = _MOTION_VERBS | frozenset({"camp", "exercise", "play", "sleep", "stay", "study"})
_LOCATIVE_VERBS = _PLACE_ACTIVITIES | frozenset({"live", "work"})
_WITH_NOMINALS = frozenset({"call", "meet"})
# The words after a capitalised first word that make it the line's subject ("Sam is…", "Mia lives…"): a person.
_SUBJECT_VERBS = (frozenset({
    "is", "was", "are", "were", "has", "had", "have", "does", "did", "will", "can", "isnt", "wasnt", "doesnt", "didnt",
    "cant", "cannot", "never", "always", "also", "still", "used", "quit", "stopped",
}) | frozenset(_PREDICATES)) - frozenset({"allergic", "allergy", "allergies"})
# Verbs/auxiliaries/adverbs that open a subject-less clause in owner notes ("Owes Mom $200", "Lent Mom $200",
# "Likes tea") so an implied owner token is placed at the start of `order`.
_SUBJECTLESS_VERBS = (
    frozenset(_PREDICATES) | _PAST | _NEGATIONS | _CHANGES | _WISHES | _SUBJECT_VERBS | frozenset({
        "do", "go", "goes", "get", "gets", "am", "could", "should", "would", "must", "always", "also", "still",
        "currently", "often", "usually", "sometimes", "just", "already", "recently",
        "owe", "owes", "owed", "lend", "lends", "lent", "borrow", "borrows", "borrowed",
        "give", "gives", "gave", "pay", "pays", "paid", "buy", "buys", "bought",
        "send", "sends", "sent", "spend", "spends", "spent", "take", "takes", "took",
        "make", "makes", "made", "keep", "keeps", "kept", "walk", "walks", "walked",
        "run", "runs", "ran", "drink", "drinks", "drank", "eat", "eats", "ate",
        "read", "reads", "play", "plays", "speak", "speaks", "spoke", "teach", "teaches", "taught",
        "write", "writes", "wrote", "drive", "drives", "drove", "ride", "rides", "rode",
        "build", "builds", "built", "meet", "meets", "met", "wear", "wears", "wore",
        "know", "knows", "knew", "see", "sees", "saw", "feel", "feels", "felt",
        "find", "finds", "found", "hold", "holds", "held", "sleep", "sleeps", "slept", "wake", "wakes", "woke",
    })
)
_SUFFIXES = (("ies", "y"), ("ing", ""), ("ed", ""), ("es", ""), ("s", ""))
# A lower-case word of six letters or more matches a longer form of itself that adds one of these endings to their
# common start ("allergy" and "allergic", "photograph" and "photography"), never another word ("intern" and
# "internet"). Names never match by prefix ("Austria" and "Australia", "Julia" and "Julian").
_ENDINGS = frozenset({"", "y", "ic", "ical", "ist", "ism", "er", "ers", "ren"})
PREFIX_LETTERS = 6


@dataclass(frozen=True)
class ClauseOrder:
    """Role-bearing tokens and unstemmed word forms, including the stop words that can show a topic's role."""
    tokens: tuple[str, ...]
    surface: tuple[str, ...]
    label: bool


@dataclass(frozen=True)
class Tokens:
    """A text's tokens (see the module doc). Each of `content`, `fixed` and `predicates` holds (token, flags) pairs,
    where flags is "" or some of "n" (negated), "c" (changed, or a simple past), "x" (contrasted) and "w" (a wish).
    `clauses` holds each clause's predicates."""
    content: frozenset[tuple[str, str]] = frozenset()
    fixed: frozenset[tuple[str, str]] = frozenset()
    predicates: frozenset[tuple[str, str]] = frozenset()
    names: frozenset[str] = frozenset()
    people: frozenset[str] = frozenset()
    # Each clause's predicates, so a negative predicate in one clause ("…and hates cats") doesn't touch another.
    clauses: frozenset[frozenset[str]] = frozenset()
    # Each clause's content words, predicates (`:p`) and relational prepositions (`>w`) in order, so a swap across a
    # verb or directional preposition ("mom owes dad" vs "dad owes mom", "Porto to Lisbon" vs "Lisbon to Porto") goes
    # to Jev while label/modifier rewordings ("Prefers black coffee" vs "Coffee: black") and swapped clauses stay carried.
    order: tuple[ClauseOrder, ...] = ()
    # Content words, predicates and fixed tokens in text order for the memory doctor's tidy-ups.
    sequence: tuple[str, ...] = ()
    # Binding tokens per clause or comma unit, for detecting values swapped across units (`_crossed`).
    units: tuple[frozenset[str], ...] = ()

    @property
    def words(self) -> frozenset[str]:
        """Every token, without its flags."""
        return frozenset(word for word, _ in self.content | self.fixed | self.predicates)


def _stem(word: str) -> str:
    for suffix, keep in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3 and not (suffix == "s" and word.endswith("ss")):
            word = word[: -len(suffix)] + keep
            if suffix in ("ing", "ed") and len(word) > 3 and word[-1] == word[-2] and word[-1] not in "lsfz":
                word = word[:-1]  # "running", "stopped": one consonant
            break
    return word[:-1] if len(word) > 3 and word.endswith("e") else word


def _number(raw: str) -> str:
    value = raw.lstrip("0") or "0"
    return f"@y{value}" if len(value) == 4 and value[:2] in ("19", "20") else f"#{value}"


def _clock(hour: str, minute: str | None, half: str | None) -> list[str]:
    h, m = int(hour), int(minute or 0)
    if half:
        if not 1 <= h <= 12:
            return [_number(hour)]
        h = h % 12 + (12 if half.lower() == "p" else 0)
    if h > 23 or m > 59:
        return [_number(hour)]
    return [f"@t{h:02d}:{m:02d}"]


def _date(month: int, day: str | None, year: str | None) -> list[str]:
    out = [f"@m{month}"]
    if day is not None and 1 <= int(day) <= 31:
        out.append(f"@d{month:02d}-{int(day):02d}")
    if year is not None:
        out.append(_number(year))
    return out


def _scan(text: str) -> list[tuple[str, object]]:
    """The text as ("fixed", [tokens]), ("word", (as written, possessive)), ("cut", None) and ("end", text) items."""
    items: list[tuple[str, object]] = []

    def sentence_dot(match: re.Match[str], abbrev: bool) -> bool:
        return match.group().endswith(".") and not (abbrev and text[match.end():].lstrip()[:1].islower())

    for match in _SCAN.finditer(text):
        group = match.lastgroup
        if match["iso"]:
            month = int(match["im"])
            fixed = _date(month, match["id"], match["iy"]) if 1 <= month <= 12 else [_number(match["iy"])]
            if match["ih"] is not None:
                fixed += _clock(match["ih"], match["imin"], None)
            items.append(("fixed", fixed))
        elif match["dm"]:
            items.append(("fixed", _date(_MONTHS[match["dmm"].lower()], match["dmd"], match["dmy"])))
            if sentence_dot(match, match["dmm"].lower() in _ABBREV_MONTHS):
                items.append(("cut", None))
        elif match["md"]:
            items.append(("fixed", _date(_MONTHS[match["mdm"].lower()], match["mdd"], match["mdy"])))
        elif match["my"]:
            items.append(("fixed", _date(_MONTHS[match["mym"].lower()], None, match["myy"])))
        elif match["clock"]:
            items.append(("fixed", _clock(match["ch"] or match["ch24"], match["cm"] or match["cm24"], match["ap"])))
            if sentence_dot(match, "." in match.group()[:-1]):
                items.append(("cut", None))
        elif group == "word":
            raw = match["word"]
            possessive = raw[-2:].lower() in ("'s", "’s")
            items.append(("word", (raw[:-2] if possessive else raw, possessive)))
        elif group == "num":
            items.append(("fixed", [_number(match["num"])]))
        elif group == "comma":
            items.append(("comma", None))
        elif group == "colon":
            items.append(("colon", None))
        else:
            items.append(("end", match.group()))
    return items


def _clauses(items: list[tuple[str, object]]) -> list[tuple[bool, list[tuple[str, object]], tuple[int, ...], bool]]:
    """The items split into clauses, each with whether it starts a sentence (where a capitalised word is no name),
    the item positions of non-splitting unit cuts, and whether "(" opened it after no sentence stop."""
    clauses: list[tuple[bool, list[tuple[str, object]], list[int], bool]] = [(True, [], [], False)]

    def starts_verb(at: int) -> bool:  # the next words open a clause of their own ("…, moved there in 2020")
        following = [value[0].casefold() for kind, value in items[at + 1:at + 3] if kind == "word"]
        return bool(following) and (following[0] in _VERB_STARTS or (
            following[0] in ("and", "but") and len(following) > 1 and following[1] in _VERB_STARTS))

    for at, (kind, value) in enumerate(items):
        if kind == "end":
            end = str(value)
            prev = items[at - 1] if at > 0 else ("", "")
            after_stop = any(c in ".!;?" for c in end) or prev[0] == "cut" or (
                prev[0] == "end" and any(c in ".!;?" for c in str(prev[1])))
            clauses.append((True, [], [], "(" in end and not after_stop))
        elif kind == "cut":
            next_kind, following = items[at + 1] if at + 1 < len(items) else ("", None)
            if next_kind == "word" and following[0][:1].isupper():
                clauses.append((True, [], [], False))
            else:
                clauses[-1][2].append(len(clauses[-1][1]))
        elif kind == "word" and value[0].casefold() in _BREAKS:
            clauses.append((False, [], [], False))
        elif kind == "comma":
            if starts_verb(at):
                clauses.append((False, [], [], False))
            else:
                clauses[-1][2].append(len(clauses[-1][1]))
        elif kind == "colon":
            if len(clauses[-1][1]) == 1 and clauses[-1][1][0][0] == "word":
                clauses[-1][1].append((kind, value))
        elif kind == "word" and value[0].casefold() == "and" and starts_verb(at) and clauses[-1][1]:
            clauses.append((False, [], [], False))
        else:
            clauses[-1][1].append((kind, value))
    return [(starts, clause, tuple(cuts), aside) for starts, clause, cuts, aside in clauses if clause]


_PERFECT = frozenset({"has", "have", "ive", "weve", "theyve", "youve", "hes", "shes"})
_PERFECT_BETWEEN = frozenset({"always", "long", "also", "just", "already", "ever", "recently", "mostly", "only"})
_FREQUENCY = frozenset({"rarely", "barely", "hardly", "seldom", "scarcely"})


def _perfect(lows: list[str], i: int, possessive: Sequence[bool] = ()) -> bool:
    """Whether the verb at `i` follows "has"/"have" (a present perfect, still true), adverbs allowed between. "He's"
    and "she's" are split like a possessive, so they count as "he has"."""
    j = i - 1
    while j >= 0 and lows[j] in _PERFECT_BETWEEN:
        j -= 1
    return j >= 0 and (lows[j] in _PERFECT or (lows[j] in ("he", "she", "it") and j < len(possessive) and possessive[j]))


def named_dates(text: str) -> list[tuple[int, int, int | None]]:
    """The calendar days `text` names, in order, as (month, day, year): the year None where the text gives none."""
    found = []
    for kind, value in _scan(text):
        if kind != "fixed":
            continue
        day = next((token for token in value if token.startswith("@d")), None)
        if day is not None:
            year = next((int(token[2:]) for token in value if token.startswith("@y")), None)
            found.append((int(day[2:4]), int(day[5:7]), year))
    return found


def tokens(text: str, *, wish: bool = False) -> Tokens:
    """The tokens of `text`. With `wish`, every clause reads as a wish too (a goal note's lines are goals)."""
    content: set[tuple[str, str]] = set()
    fixed: set[tuple[str, str]] = set()
    predicates: set[tuple[str, str]] = set()
    names: set[str] = set()
    people: set[str] = set()
    every: list[str] = []
    clause_sets: list[set[str]] = []
    ordered: list[ClauseOrder] = []
    sequence: list[str] = []
    units: list[set[str]] = []
    for starts, clause, cuts, aside in _clauses(_scan(text)):
        label = len(clause) > 1 and clause[1][0] == "colon"
        if label:
            clause = clause[:1] + clause[2:]
            cuts = tuple(cut - 1 if cut > 1 else cut for cut in cuts)
        # Each item's word as compared (lower case, no apostrophes), as written, and whether it was possessive.
        words = [(_APOSTROPHES.sub("", value[0].casefold()), *value) if kind == "word" else ("", "", False)
                 for kind, value in clause]
        lows = [low for low, _, _ in words]
        markers: set[int] = set()  # the items that are change markers, not tokens
        for i, low in enumerate(lows):
            if low in _CHANGES:
                markers.add(i)
            elif low in _CHANGE_PAIRS and i + 1 < len(lows) and lows[i + 1] == _CHANGE_PAIRS[low]:
                markers.update((i, i + 1))
        for i, low in enumerate(lows):
            if low in _WISHES:
                markers.add(i)
        wished = any(low in _WISHES for low in lows) or any(
            low in _WISH_PAIRS and i + 1 < len(lows) and (lows[i + 1] == _WISH_PAIRS[low] if isinstance(
                _WISH_PAIRS[low], str) else lows[i + 1] in _WISH_PAIRS[low]) for i, low in enumerate(lows))
        # "was born" is a fixed fact, not a past one.
        past = any(low in _PAST and not _perfect(lows, i, [p for _, _, p in words])
                   and not (low in ("was", "were") and i + 1 < len(lows) and lows[i + 1] == "born")
                   for i, low in enumerate(lows))
        wished = wished or wish
        changed = bool(markers - {i for i, low in enumerate(lows) if low in _WISHES}) or past
        clause_predicates: set[str] = set()
        clause_sets.append(clause_predicates)
        order: list[str] = []
        negated = any(low in _FREQUENCY for low in lows)  # "rarely" denies its whole clause, before or after the verb
        contrasted = False
        predicate = ""  # the clause's last predicate
        after_predicate = False  # a content word came after it
        first_word = next((i for i, (kind, _) in enumerate(clause) if kind == "word"), None)
        if first_word == 0:
            first_low = lows[0]
            second_low = lows[1] if len(lows) > 1 else ""
            if (0 in markers or first_low in _SUBJECTLESS_VERBS or (
                first_low not in _STOP and first_low not in _PEOPLE
                and first_low.endswith(("s", "ed", "ing")) and not first_low.endswith(("ss", "is", "us", "os", "as"))
                and second_low not in _SUBJECTLESS_VERBS
            )):
                order.append(_OWNER_TOKEN)
        clause_units: list[set[str]] = [set() for _ in range(len(cuts) + 1)]
        cut_at = 0
        for i, (kind, value) in enumerate(clause):
            while cut_at < len(cuts) and cuts[cut_at] <= i:
                cut_at += 1
            unit = clause_units[cut_at]
            if i in markers:
                every.append(words[i][0])  # a fact of marker words only ("Retired") is still compared by its words
                continue
            flags = ("n" if negated else "") + ("c" if changed else "") + ("x" if contrasted else "") + ("w" if wished else "")
            if kind == "fixed":
                fixed.update((token, flags) for token in value)
                sequence.extend(value)
                unit.update(value)
                continue
            low, raw, possessive = words[i]
            every.append(low)
            following = lows[i + 1] if i + 1 < len(lows) else ""
            previous = lows[i - 1] if i > 0 else ""
            country = low == "us" and (raw == "US" or previous == "the")
            if low in _NEGATIONS:
                negated = True
            elif low in _CONTRASTS or (low == "over" and predicate in _PREFERENCES) or (
                    low == "to" and predicate == "prefer" and after_predicate):
                contrasted = True
            elif low == "may":
                if raw[:1].isupper() and not (starts and i == first_word):
                    fixed.add(("@m5", flags))  # "in May"; a sentence's first "May" is the modal
                    sequence.append("@m5")
                    unit.add("@m5")
            elif low in _MONTH_WORDS:
                month = f"@m{_MONTH_WORDS[low]}"
                fixed.add((month, flags))
                sequence.append(month)
                unit.add(month)
            elif low in _PREDICATES:
                if _PREDICATES[low] == "have" and (following in _PREDICATES or following in _AUXILIARY_AFTER):
                    continue
                predicate, after_predicate = _PREDICATES[low], False
                predicates.add((predicate, flags))
                clause_predicates.add(predicate)
                order.append(":" + predicate)
                sequence.append(":" + predicate)
                unit.add(":" + predicate)
            elif low in _OWNER_WORDS and not country:
                order.append(_OWNER_TOKEN)
            elif low not in _STOP:
                after_predicate = True
                if low in _PEOPLE:
                    word = _PEOPLE[low]
                    people.add(word)
                else:
                    word = _stem(low)
                    initial = starts and i == first_word
                    subject = initial and following in _SUBJECT_VERBS
                    if country:
                        names.add(word)
                    elif raw[:1].isupper() and (not initial or possessive or subject):
                        names.add(word)
                        if possessive or subject or previous in _PEOPLE or previous == "with":
                            people.add(word)
                content.add((word, flags))
                order.append(word)
                sequence.append(word)
                unit.add(word)
            elif low in _ORDER_PIVOTS:
                order.append(">" + low)
        if len(order) > 1:
            ordered.append(ClauseOrder(tuple(order), tuple(lows), label))
        has_fixed = any(token[:1] in "@#" for token in clause_units[0])
        has_content = any(token[:1] not in ":@#" for token in clause_units[0])
        if aside and units and not clause_predicates and not (has_fixed and has_content):
            units[-1] |= clause_units[0]
            clause_units = clause_units[1:]
        units.extend(part for part in clause_units if part)
    if not (content or fixed or predicates):  # a fact of stop words only ("Likes it") is compared by all its words
        stems = [_stem(word) for word in every if word]
        return Tokens(frozenset((stem, "") for stem in stems), sequence=tuple(stems))
    return Tokens(frozenset(content), frozenset(fixed), frozenset(predicates), frozenset(names), frozenset(people),
                  frozenset(frozenset(c) for c in clause_sets if c), tuple(ordered),
                  tuple(sequence), tuple(frozenset(unit) for unit in units))


def _as_tokens(value: Tokens | str) -> Tokens:
    return tokens(value) if isinstance(value, str) else value


def _same(a: str, b: str) -> bool:
    """Two stems of one lower-case word: equal, or one a longer form of the other (see _ENDINGS)."""
    if a == b:
        return True
    if a[:1] in "@#" or min(len(a), len(b)) < PREFIX_LETTERS:
        return False
    common = 0
    for x, y in zip(a, b):
        if x != y:
            break
        common += 1
    return common >= PREFIX_LETTERS and a[common:] in _ENDINGS and b[common:] in _ENDINGS


def _predicates_agree(fact: Tokens, line: Tokens) -> bool:
    if fact.predicates and line.predicates:
        # The line has the fact's predicates, and each of the fact's clauses finds a clause of the line that holds its
        # predicates and adds no negative one: "Hates working from home" isn't "Works from home", while "Loves dogs and
        # hates cats" still carries "Loves dogs", and "Works at Google and has a dog" carries itself.
        wanted = frozenset(word for word, _ in fact.predicates)
        return fact.predicates <= line.predicates and (not line.clauses or all(
            any(own <= clause and not (clause - own) & _NEGATIVE for clause in line.clauses)
            for own in (fact.clauses or {wanted})))
    one = fact.predicates or line.predicates
    return not any(word in _NEGATIVE for word, _ in one)


def coverage(fact: Tokens | str, line: Tokens | str) -> float:
    """The share of the fact's content words and fixed tokens the line holds, each with the same flags, capped at
    PARTLY when anything in the line contradicts the fact (see the module doc)."""
    fact, line = _as_tokens(fact), _as_tokens(line)
    targets = len(fact.content) + len(fact.fixed)
    if not targets:
        if not fact.predicates:
            return 0.0
        found = sum(predicate in line.predicates for predicate in fact.predicates)
        return found / len(fact.predicates) if _predicates_agree(fact, line) else min(PARTLY, found / len(fact.predicates))
    loose = [(word, flags) for word, flags in line.content if word not in line.names]
    found = 0
    whole = True  # every fixed token, name and person of the fact is in the line
    for word, flags in fact.content:
        hit = (word, flags) in line.content or (
            word not in fact.names and word not in fact.people
            and any(other_flags == flags and _same(word, other) for other, other_flags in loose)
        )
        found += hit
        if not hit and (word in fact.names or word in fact.people):
            whole = False
    for token in fact.fixed:
        hit = token in line.fixed
        found += hit
        whole = whole and hit
    share = found / targets
    extra_people = line.people - {word for word, _ in fact.content}
    if not whole or extra_people or not _predicates_agree(fact, line) or _reordered(fact, line) or _crossed(fact, line):
        return min(PARTLY, share)
    return share


def _after_place(verb: str, complement: tuple[str, ...], topic: str) -> tuple[str, ...] | None:
    """The words after an initial place complement, or None if the topic does not fill that role."""
    if not complement or verb not in _LOCATIVE_VERBS:
        return None
    prep, *place = complement
    # Only "at" and "in" mark a place. After "to", a destination ("Drives to Porto") reads exactly like a person
    # ("Walks to Mia"), and "Mia walk" makes Mia the walker, so those stay with Jev.
    if prep not in ("at", "in"):
        return None
    if place and place[0] in ("a", "an", "the"):
        place = place[1:]
    return tuple(place[1:]) if place and place[0] == topic else None


def _fronted_topic(source: ClauseOrder, line: ClauseOrder, fact: Tokens) -> str:
    """The leading word of a label that still has the implied owner's action, if its wording shows that role."""
    if len(line.surface) < 2 or source.label or source.tokens[0] != _OWNER_TOKEN:
        return ""
    topic, action = line.surface[:2]
    rest = line.surface[2:]
    word = line.tokens[0]
    if word != _stem(topic) or word in fact.people:
        return ""
    verb, complement = source.surface[0], source.surface[1:]
    if line.label:
        if action != verb:
            return ""
        # "Google: works there" points back to the place. "Cilantro: hates" supplies the missing object.
        if rest == ("there",) and _after_place(_PREDICATES.get(verb, ""), complement, topic) == ():
            return word
        if not rest and complement == (topic,) and word not in fact.names and _PREDICATES.get(verb) in _NEGATIVE:
            return word
        return ""
    # An activity noun ("Sunday call", "YMCA swim", "Porto drive") has a bare form where the source has a finite verb.
    # A finite verb after a fronted name could make the name its subject, as in "Ben drives to work".
    finite = action[:-1] + "ies" if action.endswith("y") else action + "s"
    if verb != finite and verb != action + "es":
        return ""
    if word in _WEEKDAYS:
        for i, (prep, day) in enumerate(zip(complement, complement[1:])):
            if prep in ("on", "every", "each") and _stem(day) == word:
                remaining = complement[:i] + complement[i + 2:]
                if remaining == rest or (action in _WITH_NOMINALS and i == 1 and rest == ("with",) + remaining):
                    return word
    # "Google work" can be work involving Google, and "Singapore live" can be a broadcast.
    return word if action in _PLACE_ACTIVITIES and _after_place(action, complement, topic) == rest else ""


def _owner_swapped(pos_with: dict[str, int], pos_without: dict[str, int], people: frozenset[str]) -> bool:
    """Whether an owner token and a person swap across a shared non-preposition token when the other clause omits the
    owner ("Owes Mom $200" vs "Mom owes $200", "Lent Mom $200" vs "Mom lent $200")."""
    owner_pos = pos_with[_OWNER_TOKEN]
    verbs = [tok for tok in pos_with if tok in pos_without and tok != _OWNER_TOKEN and not tok.startswith(">")]
    persons = [tok for tok in pos_with if tok in pos_without and tok in people]
    for verb in verbs:
        vw, vwo = pos_with[verb], pos_without[verb]
        for person in persons:
            if person == verb:
                continue
            pw, pwo = pos_with[person], pos_without[person]
            if (owner_pos < vw < pw and pwo < vwo) or (pw < vw < owner_pos and vwo < pwo):
                return True
    return False


def _reordered(fact: Tokens, line: Tokens) -> bool:
    """Whether two shared words swap across a shared verb/preposition pivot within a clause (or two proper names swap,
    or two people/owner tokens swap across any pivot). Rewordings like "Coffee: black" for "Prefers black coffee" or
    "Mia is my sister" for "Sister is called Mia" have no shared pivot between them and stay carried; role swaps like
    "mom owes dad" vs "dad owes mom", "The bank owes me $500" vs "I owe the bank $500", "Owes Mom $200" vs "Mom owes
    $200", or "from Porto to Lisbon" vs "from Lisbon to Porto" go to Jev. Swaps across clauses or comma units are caught
    separately by `_crossed`."""
    names = fact.names | line.names
    people = names | fact.people | line.people
    for own in fact.order:
        own_pos: dict[str, int] = {}
        for idx, tok in enumerate(own.tokens):
            own_pos.setdefault(tok, idx)
        for other in line.order:
            other_pos: dict[str, int] = {}
            for idx, tok in enumerate(other.tokens):
                other_pos.setdefault(tok, idx)
            own_owner, other_owner = _OWNER_TOKEN in own_pos, _OWNER_TOKEN in other_pos
            topic = ""
            if own_owner and not other_owner:
                topic = _fronted_topic(own, other, fact)
            elif other_owner and not own_owner:
                topic = _fronted_topic(other, own, line)
            shared = [tok for tok in own_pos if tok in other_pos and tok != topic]
            for left_i, a in enumerate(shared):
                i, q = own_pos[a], other_pos[a]
                for b in shared[left_i + 1 :]:
                    j, p = own_pos[b], other_pos[b]
                    if p >= q:
                        continue
                    if a in names and b in names:
                        return True
                    between_own = set(own.tokens[i + 1 : j])
                    between_other = set(other.tokens[p + 1 : q])
                    if between_own & between_other:
                        return True
                    if between_own and between_other and (a in people or a == _OWNER_TOKEN) and (b in people or b == _OWNER_TOKEN):
                        return True
            if own_owner and not other_owner and _owner_swapped(own_pos, other_pos, people - {topic}):
                return True
            if other_owner and not own_owner and _owner_swapped(other_pos, own_pos, people - {topic}):
                return True
    return False


def _crossed(fact: Tokens, line: Tokens) -> bool:
    """Whether a line splits a fact unit across its own units and mixes a token from it with another unit's token
    or an extra date, time or number of the same kind ("Lives in Berlin and works in Munich" vs "Lives in Munich and
    works in Berlin", "Exams March to May 2027" vs "Exams March 2027, May 2026")."""
    if not fact.units or not line.units:
        return False
    exact = fact.names | line.names | fact.people | line.people
    all_fact = frozenset().union(*fact.units)

    def same(a: str, b: str) -> bool:
        return a == b or (a not in exact and b not in exact and a[:1] not in ":@#" and _same(a, b))

    mapped = [frozenset(f for f in all_fact for t in unit if same(f, t)) for unit in line.units]
    extras = [frozenset(t for t in unit if t[:1] in "@#" and t not in all_fact) for unit in line.units]
    present = frozenset().union(*mapped)
    for k, unit in enumerate(fact.units):
        found = unit & present
        if len(found) < 2 or any(found <= d for d in mapped):
            continue
        other_units = frozenset().union(*(other for j, other in enumerate(fact.units) if j != k))
        exclusive = found - other_units
        foreign = other_units - unit
        kinds = {_kind(t) for t in unit if t[:1] in "@#"}
        for d, extra in zip(mapped, extras):
            if (d & exclusive) and ((d & foreign) or ({_kind(t) for t in extra} & kinds)):
                return True
    return False


def _kind(token: str) -> str:
    """A fixed token's kind: a date, a month, a year, a time (`@d`, `@m`, `@y`, `@t`) or a number (`#`)."""
    return token[:2] if token.startswith("@") else token[:1]


def contradicts(fact: Tokens | str, line: Tokens | str) -> bool:
    """Whether the line puts another value where the fact has one: a fixed token of the fact is missing and the line
    has another of its kind (another date, month, year, time or number: "5 December" for "12 December"), or a name or
    person of the fact is missing and the line names another ("with Anna" for "with Marie", "Munich" for "Berlin").
    The organizer's second judge refuses such a line without asking anyone (`dom.fact_judge.first_pass`). A line that
    only leaves a detail out, or only adds a person, is not a contradiction here: `coverage` caps it, and Jev reads it.
    """
    fact, line = _as_tokens(fact), _as_tokens(line)
    fact_fixed = {token for token, _ in fact.fixed}
    line_fixed = {token for token, _ in line.fixed}
    if {_kind(token) for token in fact_fixed - line_fixed} & {_kind(token) for token in line_fixed - fact_fixed}:
        return True
    fact_words = {word for word, _ in fact.content}
    line_words = {word for word, _ in line.content}
    return bool(((fact.names | fact.people) - line_words) and ((line.names | line.people) - fact_words))


def join(parts: Iterable[Tokens]) -> Tokens:
    """What several lines hold together (a fact the plan split over a note line and a reminder)."""
    parts = list(parts)
    return Tokens(*(frozenset().union(*(getattr(part, name) for part in parts))
                    for name in ("content", "fixed", "predicates", "names", "people", "clauses")),
                  tuple(clause for part in parts for clause in part.order),
                  units=tuple(unit for part in parts for unit in part.units))


def carries(fact: Tokens | str, line: Tokens | str) -> bool:
    return coverage(fact, line) >= CARRIES


def keeps_every_detail(fact: Tokens | str, line: Tokens | str) -> bool:
    """Whether the line holds every content word, name, person, number and date of the fact, with the same flags and
    nothing contradicting it: what a rewording may never lose (the memory doctor's tidy-ups)."""
    return coverage(fact, line) >= 1.0


def keeps_order(fact: Tokens | str, line: Tokens | str) -> bool:
    """Whether the line keeps the fact's content words and fixed tokens together and in order.

    A tidy-up can join two facts or drop function words. It can't match a fact by taking its amount or date from
    one part of the proposed line and its subject from another."""
    fact, line = _as_tokens(fact), _as_tokens(line)
    wanted, offered = fact.sequence, line.sequence
    if not fact.fixed:
        # The detail check already decides whether a predicate can be omitted when there is no value to attach to it.
        wanted = tuple(word for word in wanted if not word.startswith(":"))
        offered = tuple(word for word in offered if not word.startswith(":"))
    exact = fact.names | fact.people
    size = len(wanted)
    return any(
        all(word == other if word in exact or word.startswith(":") else _same(word, other)
            for word, other in zip(wanted, offered[start : start + size]))
        for start in range(len(offered) - size + 1)
    )


def shortest(fact: Tokens | str) -> int:
    """A lower bound on the length of any text that carries the fact: its fixed tokens, names and people (all needed)
    and its shortest other content words, as many as CARRIES needs, one space apart. A predicate may be left out. No
    line for the fact can be shorter, however it is condensed."""
    fact = _as_tokens(fact)
    must: list[int] = [1] * len(fact.fixed)  # "7am" or "May 5" is longer, but one character is a safe floor
    rest: list[int] = []
    for word, _ in fact.content:
        if word in fact.people:
            must.append(2)  # "ma" is the shortest way to write some of them
        elif word in fact.names:
            must.append(len(word))
        else:
            rest.append(min(len(word), PREFIX_LETTERS))
    needed = math.ceil(CARRIES * (len(fact.content) + len(fact.fixed)) - 1e-9)
    chosen = must + sorted(rest)[: max(needed - len(must), 0)]
    return sum(chosen) + max(len(chosen) - 1, 0)


def best(fact: Tokens | str, lines: Iterable[Tokens]) -> float:
    """The highest coverage of the fact by any of the lines."""
    fact = _as_tokens(fact)
    return max((coverage(fact, line) for line in lines), default=0.0)
