"""The narrow language at the two edges of an owner-initiated mail lookup.

Only the owner's new message can supply search terms. Only a complete, unambiguous
time statement can become a shareable fact. No tools, mail headers or model output
can supply a recipient, change that search, or supply arbitrary text to a group.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import getaddresses

_START = re.compile(
    r"(?:(?:can|could|would|will) (?:you|u) )?(?:please |pls )?"
    r"(?:check|search|look (?:up|in|through)|find|read|pull up)\s+(?:in )?"
    r"(?:(?:my|our|the) )?(?P<before>[\w -]{0,65}?)\b(?:e-?mails?|gmail|inbox|mail)\b"
    r"(?P<after>.*)", re.I,
)
# A search topic must be in this message, never the previous speaker's suggestion.
_TOPIC_END = re.compile(
    r"[,?!.;:]|\s+(?:and|about|for|from|on|to|when|what|whether|if|does|do|how|tell|share|post|"
    r"send|let|please|here|in|with|again|yet)\b", re.I,
)
_NO_TOPIC = frozenset(
    "a an the my our your their his her this that those these it something anything any one about "
    "for regarding me us group chat email emails mail latest last recent booking confirmation in "
    "at when what which whether how does is do did have has can you please say says time deadline "
    "closes close ends starts open opens checkin check online boarding departure".split()
)
_FIELDS = {
    "checkin": re.compile(r"\b(?:online )?check[ -]?in\b", re.I),
    "boarding": re.compile(r"\b(?:board(?:ing)?|embark(?:ation)?)\b", re.I),
    "departure": re.compile(r"\b(?:depart(?:ure|s)?|sail(?:s|ing)?|leave[sd]?)\b", re.I),
}
_PRIVATE = re.compile(
    r"\b(?:no|not|only|never|private(?:ly)?|dm|myself|instead|without|"
    r"don['’]?t|can['’]?t|do not|won['’]?t)\b", re.I,
)
# Only this closed grammar can replace the owner's tap. Keep the entire message:
# "later", a quote, a condition or a second recipient must not be trimmed away.
_SUBJECT = r"[\w-]+(?: [\w-]+){0,5}"
_MAIL = r"(?:e-?mails?|gmail|inbox|mail)"
_WHAT = (
    r"(?:when (?:online )?check[ -]?in (?:closes|ends)|(?:the )?(?:online )?check[ -]?in (?:deadline|cutoff|closing time)|"
    r"(?:the )?(?:boarding|departure|sailing|embarkation) time|when boarding (?:starts|begins)|"
    r"(?:what time|when) we (?:board|depart|sail|leave))"
)
_HERE = r"(?:here|(?:in|with|to) (?:this|the) (?:group|chat))"
_EXPLICIT = re.compile(
    r"(?:(?:can|could|would|will) (?:you|u) )?(?:please |pls )?(?:check|search|look up|read|find) "
    rf"(?:(?:my|our|the) )?(?:{_SUBJECT} {_MAIL}|{_MAIL} (?:for|about|from) {_SUBJECT})"
    rf",? (?:and )?(?:tell (?:this group|the group|this chat|everyone here) {_WHAT}|"
    rf"(?:post|share|send) (?:{_WHAT} {_HERE}|{_HERE} {_WHAT}))[.!?]?", re.I,
)
_NONIMMEDIATE = re.compile(
    r"\b(?:if|unless|later|maybe|might|after|before|tomorrow|requested|asked|said|pretend|suggest|whether|or|"
    r"when ready|when possible|should|could have|other|different|instead|example|draft|review|preview|wait)\b", re.I,
)
_NON_TIME = re.compile(
    r"\b(?:ref(?:erence)?|numbers?|code|cabin|price|fare|names?|cost|link|address|password|pin|"
    r"amount|details|id|people|passengers?|full|whole|entire|forward|copy)\b", re.I,
)


@dataclass(frozen=True)
class Request:
    query: str
    field: str | None
    preview: bool
    explicit: bool
    online: bool


def request(words: str) -> Request | None:
    """After checking identity and direct address. A missing subject gets a private clarification."""
    if len(words) > 320 or "\n" in words:
        return None
    words = " ".join(words.split())
    # An explicit question about what a letter says asks for a lookup, never a send.
    read_only = re.fullmatch(
        r"what (?:does|did) (?:my |our |the )?([\w -]{1,60}) (?:e-?mail|mail) say(?: about | regarding )?([^.!?]*)[?]?",
        words, re.I,
    )
    if read_only:
        words = f"check my {read_only[1]} email about {read_only[2]}"
    if not (match := _START.fullmatch(words)):
        return None
    words = match[0]
    before, after = match["before"].strip(), match["after"].strip()
    if before and re.search(r"\b(?:not|no|never|don't|dont|and|or|if|whether|what|when|did|can|you)\b", before, re.I):
        return None
    if re.search(r"(?:^|\s)(?:to|from|as) (?:my|your) (?:friend|wife|partner|boss)\b", before, re.I):
        return None
    topic = before or re.sub(r"^(?:for|about|from|on|regarding)\s+", "", after, flags=re.I)
    topic = _TOPIC_END.split(topic, 1)[0].casefold()
    terms = [word for word in re.findall(r"[^\W_]+", topic) if word not in _NO_TOPIC and not word.isdigit()]
    query = " ".join(f'"{word}"' for word in terms) if 1 <= len(terms) <= 6 and len(topic) <= 70 else ""
    fields = [field for field, pattern in _FIELDS.items() if pattern.search(words)]
    field = fields[0] if len(fields) == 1 else None
    preview = len(fields) <= 1 and not _PRIVATE.search(words) and not _NON_TIME.search(words)
    if re.search(r"\b(?:tell|send to|share with) (?!this group\b|this chat\b|the group\b|everyone here\b|us\b)\w+", words, re.I):
        preview = False
    explicit = bool(preview and field and not read_only and _EXPLICIT.fullmatch(words) and not _NONIMMEDIATE.search(words))
    return Request(query, field, preview, explicit, "online" in words.casefold().split())


# No dates inferred, no timezone conversions and no free-form suffix from the mail.
_CLOCK = r"(?P<clock>(?:[1-9]|1[0-2]|0[1-9])(?::[0-5]\d)?\s*[ap]m|(?:[01]\d|2[0-3]):[0-5]\d)"
_ZONE = r"(?:\s+(?P<zone>SGT|HKT|JST|UTC|GMT|AEST|AEDT|PDT|PST|EDT|EST))?"
_TRIGGER = {
    "checkin": (r"(?:online )?check[ -]?in(?: (?:closes|ends|deadline|cutoff|must be completed))?", "Check-in closes"),
    "boarding": (r"(?:boarding|embarkation)(?: (?:starts|begins|time|opens))?", "Boarding starts"),
    "departure": (r"(?:departure(?: time)?|(?:ship |flight |train |ferry )?(?:departs|sails))", "Departure is"),
}
_TIMES = {key: re.compile(rf"{phrase}(?:: ?| (?:at |by |is )?){_CLOCK}{_ZONE}", re.I | re.ASCII)
          for key, (phrase, _) in _TRIGGER.items()}
_RELATIVE = re.compile(
    r"(?:(?:online )?check[ -]?in (?:closes|ends|must be completed)|(?:please )?complete (?:online )?check[ -]?in)"
    r" (?:at least |no later than )?(?P<n>[1-9][0-9]{0,2}) (?P<unit>hours?|days?|minutes?) (?:before|prior to) "
    r"(?:your |the )?(?:scheduled )?(?P<event>departure|sailing|boarding)", re.I | re.ASCII,
)
_CHANGED = re.compile(
    r"\b(?:amend(?:ed|ment)?|updat(?:ed|e)|chang(?:ed|e)|rescheduled|postponed|delay(?:ed)?|"
    r"cancell?ed|correction|incorrect|superseded|revised|tentative|example|ignore|disregard|unless)\b", re.I,
)


def _time(field: str, line: str) -> str | None:
    if field == "checkin" and (relative := _RELATIVE.fullmatch(line)):
        n = int(relative["n"])
        unit = relative["unit"].lower().rstrip("s") + ("s" if n != 1 else "")
        label = "Online check-in" if "online" in line.lower() else "Check-in"
        when = f"{n} {unit} before {relative['event'].lower()}"
        if "complete" in line.lower() or "at least" in line.lower():
            return f"Complete {label.lower()} at least {when}."
        return f"{label} closes {when}."
    if match := _TIMES[field].fullmatch(line):
        label = _TRIGGER[field][1]
        if field == "checkin":
            # "Check-in: 14:00" is often the opening time.
            if not re.search(r"\b(?:closes|ends|deadline|cutoff|completed)\b", line, re.I):
                return None
            if line.lower().startswith("online"):
                label = "Online check-in closes"
        clock = match["clock"].upper().replace(" ", "")
        zone = " " + match["zone"].upper() if match["zone"] else ""
        return f"{label} at {clock}{zone}."
    return None


def fact(field: str | None, subject: str, text: str) -> str | None:
    """Fail closed on more than one candidate, qualifications, a correction or a clipped source."""
    if not field or text.endswith("[cut]") or _CHANGED.search(subject + "\n" + text):
        return None
    lines = [line.strip().removesuffix(".") for line in re.split(r"\n|(?<=\.)\s+", text) if _FIELDS[field].search(line)]
    return _time(field, lines[0]) if len(lines) == 1 else None


def verified(request: Request, message: dict, answer: str, now: datetime) -> bool:
    """Check evidence for an undo-window send, never a general judgment of a sender's trustworthiness.

    An imported, forwarded, old or oddly structured letter stays on a card. A single
    Gmail receiving hop and aligned signing and From domains are required. Never
    trust a sender's display name, an arbitrary pass token or the last copy of a header.
    """
    if not request.explicit or request.online and "online" not in answer.lower():
        return False
    try:
        age = now.timestamp() - int(message["internalDate"]) / 1000
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    if not 0 <= age <= timedelta(days=180).total_seconds():
        return False
    if not message.get("labelIds") or {"SENT", "DRAFT", "SPAM", "TRASH"}.intersection(message["labelIds"]):
        return False
    fields: dict[str, list[str]] = {}
    for header in message.get("payload", {}).get("headers", ()):
        if isinstance(header, dict):
            fields.setdefault(str(header.get("name", "")).lower(), []).append(
                " ".join(str(header.get("value", "")).lower().split())
            )
    if any(len(fields.get(name, [])) != 1 for name in ("from", "authentication-results", "subject")):
        return False
    subject = fields["subject"][0]
    if re.match(r"(?:fwd?|re)\s*:", subject) or any(
        word.strip('"') not in re.findall(r"[^\W_]+", subject) for word in request.query.split()
    ):
        return False
    if not any(re.search(r"\bby mx\.google\.com(?:\s|$)", value) for value in fields.get("received", ())):
        return False
    senders = getaddresses(fields["from"])
    if len(senders) != 1 or not re.fullmatch(r"[^@\s]+@[a-z0-9.-]+\.[a-z]{2,}", senders[0][1]):
        return False
    domain = re.escape(senders[0][1].split("@")[1])
    host, *checks = (item.strip() for item in fields["authentication-results"][0].split(";"))
    if host != "mx.google.com":
        return False
    # Never read a clause inside a comment as a result or an identifier.
    checks = [re.sub(r"\([^()]*\)", "", item) for item in checks]
    return all(
        len(rows := [item for item in checks if item.startswith(method + "=")]) == 1
        and rows[0].startswith(method + "=pass ")
        and re.search(rf" {header}{domain}(?: |$)", rows[0])
        for method, header in (("dkim", r"header\.i=[^@\s]*@"), ("dmarc", r"header\.from="))
    )
