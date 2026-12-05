"""Tell a note to show the owner from an instruction meant for Dom.

A reminder's text is sent word for word, so text such as "every morning send me a brief of the news" (typically an
imported assistant task that was classified as a reminder) must be held for the owner or turned into a job instead.

The check is a fixed rule, with no model: reminders keep going out when every model is down, and rows saved before the
rule existed are judged the same way as new ones. It only looks at the start of a sentence or clause and wants a clear
sign of work for an assistant, so an ordinary note ("send Sam the report", "remind me to call mum") passes. A note it
wrongly holds costs the owner one tap ("Send as written")."""

from __future__ import annotations

import hashlib
import re
import unicodedata

from dom.style import DASHES

_HYPHENS = str.maketrans({dash: " - " for dash in DASHES})
_DAY = r"(?:mon|tues|wednes|thurs|fri|satur|sun)day"
# Greetings, politeness, cadence and clock phrases that come before the verb.
_LEAD = re.compile(
    r"(?:(?:hey|hi|ok|okay|so|also|and|then|dom|please|pls|plz|kindly|just)\b"
    r"|(?:can|could|would|will) you\b"
    r"|i(?:'d like| want| need| would like) you to\b"
    rf"|(?:every|each) (?:single |other )?(?:day|morning|afternoon|evening|night|week ?day|weekend|week|month|{_DAY})s?\b"
    r"|(?:daily|weekly|nightly|monthly)(?=\s*(?:[,:\-]|at\b))"
    r"|(?:in the|this|tomorrow) (?:morning|afternoon|evening)\b"
    rf"|on (?:week ?days|weekends|{_DAY}s?)\b"
    r"|at \d{1,2}(?:[:.]\d{2})?(?: ?[ap]\.?m\b\.?)?(?![\d:])"
    r"|[\s,:;.\-*•]+)"
)
_CLAUSE_BREAK = re.compile(r"[.!?;:\n]\s*|\bthen\b\s*")
_READER = r"(?:me|us|the (?:user|owner))\b"
_PRODUCT = r"(?:brief|briefing|digest|round-?up|rundown|recap|summary)s?\b"
_DELIVERABLE = (
    r"(?:brief|briefing|summary|summaries|digest|report|round-?up|recap|rundown|overview|headlines|news|forecast|"
    r"weather|quote|affirmation|joke|fact|lesson|tips?|word of the day|vocabulary|prompt|analysis|suggestions?|"
    r"recommendations?|ideas|updates? (?:on|about)|agenda)\b"
)
_NOT_TO_SOMEONE_ELSE = rf"(?!\s+to\s+(?!{_READER}))"

_AT_CLAUSE_START = tuple(re.compile(pattern) for pattern in (
    # "send me a brief of...", "give the user today's weather"
    r"(?:send|give|text|message|dm|e-?mail|share|provide|deliver|show|write|prepare|compile|generate|create|draft|"
    rf"compose|make|put together|produce|get|bring|fetch|find|tell) {_READER}[^.!?\n]{{0,70}}?\b{_DELIVERABLE}",
    # "compile a morning news digest"
    r"(?:send|give|share|provide|deliver|compile|generate|compose|produce|put together|prepare|create) "
    r"(?:(?:a|an|the|my) )?(?:[\w'-]+ ){0,2}?(?:morning|daily|evening|nightly|news)(?: [\w'-]+)? "
    rf"{_PRODUCT}{_NOT_TO_SOMEONE_ELSE}",
    # "morning brief: weather, calendar..."
    r"(?:my )?(?:morning|daily|evening|nightly|weekly|news) (?:news )?(?:brief|briefing|digest|round-?up|rundown)"
    r"(?:\s*(?::| - )| (?:of|covering|including)\b| with (?:the )?(?:top|latest|weather|news|headlines)\b)",
    # "search for flights and tell me...", "check my inbox and summarise it"
    r"(?:search|look up|lookup|check|find|fetch|research|monitor|track|scan|browse|review|gather|pull|read|go through)\b"
    r"[^.!?\n]{0,120}?\b(?:and|then)\b(?: then)? (?:(?:tell|send|notify|alert|give|message|share|brief|update) "
    rf"{_READER}|let me know\b|summari[sz]e\b|report back\b)",
    r"(?:search|browse) (?:the )?(?:web|internet|online)\b",
    r"(?:search|scan|browse) (?:for )?(?:the )?(?:latest|today's|new)\b",
    # "notify me if the price drops"
    rf"(?:tell|notify|alert|message|ping|text|update|warn) {_READER} (?:if|when|whenever|whether|about (?:any|new|the latest))\b",
    r"let me know (?:if|when|whenever|whether)\b",
    # "remind the user to...": written about the reader, not to them
    r"(?:remind|ask|tell|send|notify|prompt|encourage|alert|message|give|help|brief|update|greet|motivate|"
    r"check in (?:with|on)) the (?:user|owner)\b",
    r"summari[sz]e (?:(?:the|my|today's|yesterday's|this week's) )?(?:latest|top|news|headlines|unread|inbox|e-?mails)\b",
    r"ask me (?:how|what|about|whether|if|to rate)\b",
))
_ANYWHERE = re.compile(
    r"\byou are (?:an?|my) (?:[\w'-]+ ){0,2}(?:assistant|coach|tutor|bot)\b"
    r"|\byour (?:task|job) is to\b"
    r"|\bas (?:an?|my) (?:ai )?assistant\b"
    r"|\b(?:respond|reply) only with\b"
    r"|\bthe (?:user|owner)'s (?:calendar|inbox|e-?mails|day|schedule)\b"
    r"|\bif there(?:'s| is| are) (?:nothing|no)\b[^.!?\n]{0,60}\b(?:don't|do not|skip) (?:send|message|reply|notify)"
)


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).replace("’", "'").translate(_HYPHENS).casefold()
    return "\n".join(" ".join(line.split()) for line in text.splitlines()).strip()


def reads_as_instruction(text: str) -> bool:
    """Whether `text` reads as work for an assistant rather than a note the owner can be sent as it is."""
    plain = _plain(text)
    if _ANYWHERE.search(plain):
        return True
    for start in (0, *(found.end() for found in _CLAUSE_BREAK.finditer(plain))):
        while lead := _LEAD.match(plain, start):
            start = lead.end()
        if any(pattern.match(plain, start) for pattern in _AT_CLAUSE_START):
            return True
    return False


def repeats_instruction(message: str, instruction: str) -> bool:
    """Whether a composed message hands a job's instruction back to the owner instead of carrying it out."""
    wanted = " ".join(_plain(instruction).split()).rstrip(".!")
    return (len(wanted) >= 60 or reads_as_instruction(instruction)) and wanted in " ".join(_plain(message).split())


def text_digest(text: str) -> str:
    """A stable key for one reminder text, so the owner's "send as written" holds for those words only."""
    return hashlib.sha256(" ".join(_plain(text).split()).encode()).hexdigest()[:32]
