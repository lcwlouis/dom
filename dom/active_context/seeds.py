"""The seed activity list, its lifetimes, the learning synonyms, the covers and the typed templates (spec §3)."""

from __future__ import annotations

from dataclasses import dataclass

MAX_FAMILIES = 12
MAX_SPECIFICS = 12
DRAFTED_LIFETIME_MINUTES = 4 * 60
MAX_LIFETIME_MINUTES = 24 * 60
BUSY = "busy"
COVER_FAMILIES = ("at_home", "resting")  # a cover only replaces one of these, or no pick (§3.5)


@dataclass(frozen=True)
class SeedFamily:
    family: str
    general: str
    slot: str | None
    lifetime_minutes: int | None  # None: the deadline, else 12 h (travelling)
    specifics: tuple[tuple[str, str | None], ...]


# "{part}" and "{until}" are slots code fills; the predicate itself never holds one (§3.1).
SEED_FAMILIES: tuple[SeedFamily, ...] = (
    SeedFamily("out", "is out", "part", 6 * 60, (("is out to eat", "part"), ("is out for drinks", "part"), ("is at a show", "part"))),
    SeedFamily("travelling", "is travelling", "until", 12 * 60, (("is on a flight", "until"), ("is on the road", "until"))),
    SeedFamily("working", "is working", "part", 4 * 60, (("is in meetings", "part"), ("is working late", None))),
    SeedFamily("errands", "is out and about", "part", 2 * 60, (("is running errands", "part"), ("is at the gym", "part"))),
    SeedFamily("at_home", "is at home", "part", 6 * 60, (("is staying in", "part"),)),
    SeedFamily("resting", "is resting", "part", 8 * 60, (("is asleep", None), ("is taking a nap", None))),
    SeedFamily(BUSY, "is busy", "part", 3 * 60, ()),
)
DEADLINE_FAMILIES = frozenset({"travelling"})  # their lifetime is the typed deadline when there is one

# The learning word check (§4.3): words that tie an owner's group message to a seed family's entries.
SYNONYMS: dict[str, tuple[str, ...]] = {
    "out": ("out", "eat", "eating", "dinner", "lunch", "brunch", "food", "drinks", "drink", "drinking", "bar", "pub",
            "show", "gig", "concert", "movie", "cinema", "restaurant"),
    "travelling": ("flight", "flying", "plane", "airport", "road", "drive", "driving", "trip", "travel", "travelling",
                   "traveling", "train"),
    "working": ("work", "working", "meeting", "meetings", "office", "late", "call", "calls"),
    "errands": ("errand", "errands", "shopping", "groceries", "gym", "workout", "store", "shops"),
    "at_home": ("home", "staying", "in", "couch"),
    "resting": ("rest", "resting", "sleep", "asleep", "nap", "napping", "bed"),
}

COVERS = {"tired": "is too tired to hang out", "lot_on": "has a lot on"}

AVAILABILITY_TEMPLATES = {
    "slow": "The owner is busy and slow to reply until around {t}.",
    "away": "The owner is away and won't see messages until around {t}.",
}
AVAILABILITY_FOR_NOW = {
    "slow": "The owner is busy and slow to reply for now.",
    "away": "The owner is away and won't see messages for now.",
}
DIRECTIVE_LINES = {
    ("media", "less"): "Go easy on stickers and GIFs here for now.",
    ("media", "off"): "Send no stickers or GIFs here for now.",
    ("pace", "quiet"): "Keep quiet here for now: answer only when someone talks to you directly.",
    ("tone", "low_key"): "Keep it low-key and calm here for now.",
}
TYPED_FIXED_TEXT = (
    *(template.split("{t}")[0].strip() for template in AVAILABILITY_TEMPLATES.values()),
    *AVAILABILITY_FOR_NOW.values(),
)
