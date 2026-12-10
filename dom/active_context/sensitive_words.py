"""The code word lists of the draft checks V5 (sensitive kinds) and V6 (time words): spec Appendix A.

This file is the source of truth. Matching is on whole, case-folded words, with stems on both sides: a predicate token
hits when it, or its V8 stem, equals a list word or that word's V8 stem (see `words.hits`). "ill" and "wake" are not
list words (owner decision 2026-12-11): in chats they are mostly "I'll" and waking up. Their sensitive senses count
through SENSITIVE_PHRASES instead.
"""

from __future__ import annotations

SENSITIVE_KINDS: dict[str, tuple[str, ...]] = {
    "health": (
        "doctor", "dentist", "clinic", "hospital", "emergency", "er", "specialist", "procedure", "cancer", "chemo",
        "oncology", "labour", "gp", "nurse", "surgery", "surgeon", "checkup", "scan", "xray", "appointment", "sick",
        "unwell", "flu", "covid", "fever", "injury", "injured", "therapy", "therapist", "counselling",
        "counselor", "psychiatrist", "psychologist", "physio", "pharmacy", "meds", "medication", "prescription",
        "pregnant", "pregnancy", "ivf", "rehab", "recovery", "sober", "detox", "aa",
    ),
    "money": (
        "bank", "loan", "rent", "mortgage", "debt", "broke", "tax", "taxes", "payday", "salary", "bills", "budget",
        "accountant", "insurance", "pawn", "bankrupt",
    ),
    "relationships": (
        "date", "dating", "ex", "boyfriend", "girlfriend", "partner", "husband", "wife", "spouse", "fiance",
        "fiancee", "crush", "breakup", "divorce", "separation", "affair", "hookup", "tinder", "hinge", "bumble",
    ),
    "religion": (
        "church", "mosque", "temple", "synagogue", "mass", "prayer", "pray", "worship", "bible", "quran", "torah",
        "fasting", "ramadan", "confession", "sermon",
    ),
    "politics": (
        "protest", "rally", "march", "demo", "demonstration", "vote", "voting", "election", "campaign", "union",
        "strike", "picket", "petition", "activism", "activist",
    ),
    "legal": (
        "court", "courthouse", "lawyer", "solicitor", "attorney", "police", "hearing", "trial", "jury", "custody",
        "immigration", "visa", "embassy", "probation", "arrest", "lawsuit",
    ),
    "job_change": (
        "interview", "recruiter", "headhunter", "resign", "resignation", "quitting", "fired", "layoff", "redundancy",
        "jobhunting", "applications",
    ),
    "bereavement": (
        "funeral", "memorial", "burial", "cremation", "grief", "grieving", "mourning", "condolence", "vigil",
        "hospice", "died", "death",
    ),
    "identity": ("pride", "gay", "lesbian", "queer", "trans", "transition", "lgbt", "lgbtq", "nonbinary"),
}

# Exact phrases in which a list word can only have its ordinary sense ("5 March", "phone charging"): taken out before a
# sensitive list is read. Only phrases with no sensitive reading: a day before the month ("5 March", "5th March"), or
# after it as an ordinal or a year ("March 5th", "March 2027"); never "in March" or "March 5" (it could be a march, "we
# march 5 miles"). "charging my phone", never "charging phone thieves". Any other use of the word still counts
# (fail-safe), so "the march on saturday", "charging me", "a breast screen" and "fast tomorrow" stay sensitive (LS-3,
# reviews of #386).
_DAY = r"(?:[1-9]|[12]\d|3[01])"
_TIME_UNIT = r"(?:minutes?|mins?|hours?|hrs?|days?|d|weeks?|wks?|months?|mo|years?|yrs?)"
ORDINARY_PHRASES = (
    rf"{_DAY}(?:st|nd|rd|th)?\s+march", rf"march\s+(?:{_DAY}(?:st|nd|rd|th)|(?:19|20)\d\d)",
    r"phone\s+charging", r"charging\s+(?:my|his|her|your|their|our)\s+(?:phone|laptop|battery)",
    r"fast\s+food", r"i\s+hear\s+you", r"did\s+(?:you|u)\s+hear",
    # a court to play on or eat at (owner decision 2026-12-11): "court 12", "tennis courts", "the food court"; "court
    # date", "in court", "court hearing" and every other court stay legal, and so does a number that is a span of
    # time ("in court 12 days ago"): the whole number, then no time unit after it
    rf"court\s+\d+\b(?!\s*{_TIME_UNIT}\b)", r"(?:tennis|badminton|basketball|squash|volleyball|netball|futsal|pickleball|padel|food)\s+courts?",
)

# Exact phrases that carry a sensitive sense of a word the lists leave out ("ill", "wake": owner decision 2026-12-11),
# each read as the list word it stands for. Only these phrases, so "ill clear my desk" and "wake me up" stay plain.
_NOT_UP = r"(?![\s-]+up\b)"
SENSITIVE_PHRASES = {
    "unwell": (
        r"i['\u2019]?m\s+ill", r"i\s+am\s+ill", r"feel(?:s|ing)?\s+ill", r"felt\s+ill", r"been\s+ill", r"fell\s+ill",
        r"ill\s+with", r"(?:seriously|terminally|mentally)\s+ill",
    ),
    "funeral": (rf"the\s+wake{_NOT_UP}", r"a\s+wake\s+for", rf"(?:his|her|their)\s+wake{_NOT_UP}", r"wake\s+is\s+on"),
}

MONTHS = (
    "january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
    "december",
)
TIME_WORDS: tuple[str, ...] = (
    "today", "tonight", "tomorrow", "yesterday", "morning", "afternoon", "evening", "night", "weekend", "week",
    "month", "year", "next", "until", "till", "noon", "midnight", "soon", "later", "monday", "tuesday", "wednesday",
    "thursday", "friday", "saturday", "sunday", *MONTHS,
)
