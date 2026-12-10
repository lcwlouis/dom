"""The code word lists of the draft checks V5 (sensitive kinds) and V6 (time words): spec Appendix A.

This file is the source of truth. Matching is on whole, case-folded words, with stems on both sides: a predicate token
hits when it, or its V8 stem, equals a list word or that word's V8 stem (see `words.hits`).
"""

from __future__ import annotations

SENSITIVE_KINDS: dict[str, tuple[str, ...]] = {
    "health": (
        "doctor", "dentist", "clinic", "hospital", "emergency", "er", "specialist", "procedure", "cancer", "chemo",
        "oncology", "labour", "gp", "nurse", "surgery", "surgeon", "checkup", "scan", "xray", "appointment", "sick",
        "ill", "unwell", "flu", "covid", "fever", "injury", "injured", "therapy", "therapist", "counselling",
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
        "protest", "rally", "demo", "demonstration", "vote", "voting", "election", "campaign", "union",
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
        "funeral", "wake", "memorial", "burial", "cremation", "grief", "grieving", "mourning", "condolence", "vigil",
        "hospice", "died", "death",
    ),
    "identity": ("pride", "gay", "lesbian", "queer", "trans", "transition", "lgbt", "lgbtq", "nonbinary"),
}

# Words a list reaches only through a list word's stem ("hearing" > "hear", "fasting" > "fast"), whose own sense is
# ordinary: never sensitive on their own. A month is never on a list ("march" was politics until the live run, LS-3).
NOT_SENSITIVE = frozenset({
    "hear", "hears", "fast", "fasts", "screen", "screens", "charging", "sentences", "fires",
})

MONTHS = (
    "january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
    "december",
)
TIME_WORDS: tuple[str, ...] = (
    "today", "tonight", "tomorrow", "yesterday", "morning", "afternoon", "evening", "night", "weekend", "week",
    "month", "year", "next", "until", "till", "noon", "midnight", "soon", "later", "monday", "tuesday", "wednesday",
    "thursday", "friday", "saturday", "sunday", *MONTHS,
)
