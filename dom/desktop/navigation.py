"""Bounded observations for the owner's browser task."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from pathlib import PurePosixPath
from urllib.parse import parse_qsl, urlsplit


class Blocked(StrEnum):
    PAGE_CYCLE = "page_cycle"
    FIELD_NOT_RETAINED = "field_not_retained"
    SUBMIT_UNVERIFIED = "submit_unverified"
    SUBMITTED_UNCONFIRMED = "submitted_unconfirmed"
    EXPORT_STALLED = "export_stalled"
    HANDOFF_UNVERIFIED = "handoff_unverified"
    DOWNLOAD_EMPTY = "download_empty"
    DOWNLOAD_INVALID = "download_invalid"
    DOWNLOAD_MISSING = "download_missing"


UNCONFIRMED_DETAIL = (
    "I tried to submit the form, but I couldn't confirm it saved.",
    "Check the site's saved records or the submission status before trying again.",
)


INVALID_EXPORT_DETAIL = (
    "I couldn't verify the export. Check the file's format, columns and rows.",
    "Check the original export and its status before trying again.",
)
EMPTY_EXPORT_DETAIL = ("The export was empty.", "Check the source and export status before trying again.")
UNVERIFIED_DETAIL = (
    "I found no proof that the requested action completed.",
    "Check the record and its status before trying again. For a payment, check whether it settled.",
)


_MESSAGES = {
    Blocked.PAGE_CYCLE: "Pagination returned to a page already visited.",
    Blocked.FIELD_NOT_RETAINED: "The page did not keep a form value after it was filled.",
    Blocked.SUBMIT_UNVERIFIED: " ".join(UNVERIFIED_DETAIL),
    Blocked.SUBMITTED_UNCONFIRMED: " ".join(UNCONFIRMED_DETAIL),
    Blocked.EXPORT_STALLED: "The export stopped reporting progress.",
    Blocked.HANDOFF_UNVERIFIED: "The browser page was not checked after the handoff.",
    Blocked.DOWNLOAD_EMPTY: " ".join(EMPTY_EXPORT_DETAIL),
    Blocked.DOWNLOAD_INVALID: " ".join(INVALID_EXPORT_DETAIL),
    Blocked.DOWNLOAD_MISSING: "The requested download was not available.",
}
_PAGE = re.compile(r"(?im)^\s*(?:#+\s*)?page\s+(\d+)\s+of\s+(\d+)\b")
_NEXT = re.compile(r"^(?:next(?: page)?\b|[›»→]$)", re.I)
_WRITE = re.compile(r"\b(?:submit|save|confirm|send|place order|pay|create|post|apply|continue)\b", re.I)
# Work whose point is something kept, sent or bought. An entry made for it is always held until a record proves it.
_RECORD_WORK = re.compile(
    r"\b(?:forms?|sav(?:e|es|ing)(?!\s+(?:a\s+|the\s+)?screenshots?\b)|send(?:s|ing)?(?!\s+(?:me|us)\b)|"
    r"order(?:s|ing)?(?!\s+to\b)|buy(?:ing)?|purchas\w+|check\s?out|book(?:s|ing|ings)?|reserv\w+|pay\w*|transfer\w*|"
    r"donat\w+|regist\w+|sign\s?-?up|enrol\w*|appl(?:y|ies|ying|ications?)|publish\w*|post(?:s|ing)?|upload\w*|"
    r"join\w*|rsvp\w*|sign\s+(?:me|us)\s+up|contests?|competitions?|prizes?|giveaways?|raffles?|entry fees?|"
    r"reviews?|ratings?|rate|subscriptions?|payouts?|bets?|wager\w*|tournaments?|leaderboards?|"
    r"expenses?|invoices?|surveys?|feedback|requests?|claims?|tickets?|comments?|messages?|e-?mails?|records?|"
    r"accounts?|delet\w+|cancel\w*|subscri\w+|vot(?:e|es|ing)|confirm\w*|creat(?:e|es|ing)|updat(?:e|es|ing))\b",
    re.I,
)
_GAME = re.compile(r"\b(?:games?|puzzles?|wordle|quiz(?:zes)?|riddles?|crosswords?|trivia)\b", re.I)
_PLAY = re.compile(
    r"(?:^|[,.;:!?]\s*|\b(?:and|then|please|you|you to|try to)\s+)"
    r"(?:play(?!\s+(?:(?:a|the|this|that)\s+)?(?:video|tutorial|recording|song|trailer)\b)|"
    r"solve|guess|answer|beat|finish|complete|win|submit\s+(?:guesses|answers)|do\s+(?:the\s+)?wordle)\b",
    re.I,
)
_GAME_CONTROL = re.compile(r"\b(?:guess(?:es)?|answer|word|tile|letter|puzzle|game|quiz|trivia)\b", re.I)
# Words that appear while a page is still sending, or once it could not.
_UNSETTLED = (
    r"\b(?:submitting|sending|saving|loading|connecting|uploading|processing|pending|awaiting|please wait|one moment|"
    r"in progress|(?:network|server|connection) error|offline|timed? ?out|failed|something went wrong)\b"
)
ENTRY = "entry:"  # prefix of a `watch` token that observes an in-page entry instead of a GET form
ENTRY_SECONDS = 1.5  # the shortest time an entry is watched before the page may show it is over
IGNORED_SECONDS = 5.0  # the same for a press the page did not react to at all, such as a word a game does not take
HELD_LIMIT = 3  # refused presses before the owner is asked, or the task ends
_PRESSES = frozenset({"enter", "return", "numpadenter", "kp_enter", "\n", "\r", "\r\n", "space", "spacebar", " "})
RECEIPT_ROWS = 20
RECEIPT_ROW_BYTES = 100
_ETA = re.compile(r"\b(?:eta|time remaining)\s*:?\s*(\d{1,6})\s*(seconds?|secs?|minutes?|mins?)\b", re.I)


def page_text(data: object) -> str:
    text = data.get("markdown") if isinstance(data, dict) else data
    return text[:32_000] if isinstance(text, str) else ""


def element_for(items: object, target: str | int) -> dict | None:
    if not isinstance(items, list):
        return None
    for item in items[:80]:
        if not isinstance(item, dict):
            continue
        if isinstance(target, int) and item.get("index") == target:
            return item
        if isinstance(target, str) and (item.get("selector") == target
                                        or item.get("id") and "#" + str(item["id"]) == target):
            return item
    return None


def target_identity(element: dict) -> tuple:
    return tuple(element.get(key) for key in ("tag", "id", "type", "selector", "href", "text"))


def same_listed_target(listed: dict, observed: object) -> bool:
    if not isinstance(observed, dict) or listed.get("tag") != observed.get("tag"):
        return False
    return str(listed.get("text") or "").split() == str(observed.get("text") or "").split()


def indexed_targets(items: object) -> dict[int, tuple]:
    if not isinstance(items, list):
        return {}
    return {
        item["index"]: target_identity(item)
        for item in items[:80] if isinstance(item, dict) and type(item.get("index")) is int
    }


def is_submit(element: dict) -> bool:
    text = str(element.get("text", ""))
    method = element.get("method") or ""
    submit_control = element.get("type") in ("submit", "image") and element.get("hasForm", True)
    if (submit_control and method in ("post", "put", "patch", "delete")) or element.get("script_submit"):
        return True
    if (text.strip().casefold() == "continue"
            or method in ("", "get") and (element.get("read_form")
                                          or re.search(r"\b(?:filter(?:s|ing)?|sort(?:ing)?)\b", text, re.I))
            or re.match(r"^apply\b", text.strip(), re.I) and not element.get("hasForm", False)
            or element.get("search") or element.get("consent") or text.strip().casefold() == "search"
            or re.search(r"\b(?:cookie|consent|privacy preferences)\b", text, re.I)
            or element.get("tag") == "a" and element.get("role") != "button"):
        return False
    return submit_control or bool(_WRITE.search(text) or re.match(r"^\s*(?:join|rsvp|sign up|register)\b", text, re.I))


def pressed_key(key: str) -> str:
    """The key a chord ends in: a site may take Control+Enter or the number pad's Enter for the same press."""
    last = key.casefold().rsplit("+", 1)[-1]
    return last.strip(" ") or last


def activates(key: str) -> bool:
    return pressed_key(key) in _PRESSES


def game_key(target: dict) -> bool:
    """A stand-alone submit key on a game board, not a form's Enter button."""
    return bool(
        target.get("hasForm") is False and (target.get("tag") == "button" or target.get("role") == "button")
        and normalized(str(target.get("text") or "")) in {"enter", "guess", "check answer", "check guess"}
    )


def game_entry(brief: str, target: dict) -> bool:
    """Require game intent and a game control. Unknown submissions keep the ordinary receipt requirement."""
    # A URL can contain the name of a game. Keep any punctuation that introduces the actual request.
    words = re.sub(r"https?://\S*[^,.;:!?\s]", " ", brief, flags=re.I).strip()
    if (not _GAME.search(words) or not _PLAY.search(words) or _RECORD_WORK.search(brief)
            or re.search(r"\b(?:do not|don['’]?t|never|without)\s+(?:play|solv|answer|guess|beat|finish|complete|win|submit|do)", words, re.I)):
        return False
    # Enter with nothing focused goes to the page's key handler. A focused submit button needs its own label.
    if target.get("tag") in ("body", "html") or game_key(target):
        return True
    label = " ".join(str(target.get(key) or "") for key in ("text", "placeholder", "submitter"))
    return bool(_GAME_CONTROL.search(label) and not _RECORD_WORK.search(label) and not re.search(r"\bscores?\b", label, re.I))


def is_next(element: dict) -> bool:
    return bool(_NEXT.search(str(element.get("text", "")).strip()))


def normalized(text: str) -> str:
    # Preserve number precision and signs while accepting grouped numbers and currency formatting.
    text = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", text.casefold())
    text = re.sub(r"[$€£¥]", "", text)
    text = re.sub(r"(?<![\w.])(-?\d+)\.(\d+)(?![\w.])",
                  lambda m: (m[1] + "." + m[2].rstrip("0")).rstrip("."), text)
    return " ".join(text.split())


def includes(snippet: str, value: str) -> bool:
    if not value:
        return False
    left = r"(?<![\w.-])" if value[0].isdigit() else r"(?<![\w.])"
    return bool(re.search(left + re.escape(value) + r"(?![\w.])", snippet))


def receipt_row(text: str) -> str:
    text = " ".join(text.split())
    while len(json.dumps(text, ensure_ascii=False).encode()) > RECEIPT_ROW_BYTES:
        text = text[:-1]
    return normalized(text)


def page_key(url: str) -> tuple:
    return urlsplit(url)[:4]


def document_identity(snapshot: dict) -> tuple[float, str] | None:
    origin = snapshot.get("time_origin")
    url = snapshot.get("navigation_url")
    if type(origin) in (int, float) and origin > 0 and isinstance(url, str) and url:
        return origin, url
    return None


_ERROR = re.compile(r"(?im)^\s*(?:[#>*-]+\s*)?(?:error\b|network error\b|server error\b|failed to\b)")
_FAILURE = re.compile(
    r"\b(?:declined|unable|failed|not charged|not saved|not placed|not confirmed|not created|"
    r"rejected|denied|unsuccessful|cancelled|canceled|could not|couldn['’]t|cannot|can['’]t|"
    r"went wrong|insufficient|refused|voided|problems?|invalid|try again|"
    r"rechazad[oa]s?|reembolsad[oa]s?|pendiente|anulad[oa]s?|refund(?:ed)?|revers(?:al|ed)|pending|processing|awaiting|on hold|in progress|disputed|expired|"
    r"(?:http|status)\s*[: ]?\s*[45]\d{2})\b",
    re.I,
)
_CONFIRMATION = re.compile(
    r"\b(?:successfully\s+(?:saved|placed|confirmed|created)|"
    r"(?:order|payment|record|submission|transaction)\s+(?:(?:was|has been)\s+)?"
    r"(?:saved|placed|confirmed|created))\b|"
    r"^\s*(?:#+\s*)?(?:saved|placed|confirmed|created)[.!]\s*$",
    re.I | re.M,
)
_ID_PATTERN = r"\b(?:EXP|REC|ORD|ORDER|RCP|TXN)-[0-9]{1,16}\b|\b(?:order|receipt|payment|transaction|record)\s*(?:id\s*[:#]?|#)\s*[A-Z0-9][A-Z0-9-]{2,31}\b"
_RECORD_ID = re.compile(_ID_PATTERN, re.I)
_SETTLED = frozenset({"saved", "placed", "confirmed", "created", "paid", "captured", "settled", "successful",
                      "succeeded", "complete", "completed", "approved", "success", "ok"})
_STATUS_LABEL = re.compile(r"\b(?:(?:payment|order|transaction)\s+)?status\s*:\s*([^.;|\n]+)", re.I)
_PAYMENT_LABEL = re.compile(r"(?im)^\s*(?:[#>*-]+\s*)?(?:your\s+)?(?:payment|transaction|card|charge)\s*:?\s+(.+)$")


class Effect(StrEnum):
    RECORD = "record"
    PAYMENT = "payment"
    DRAFT = "draft"


def submit_effect(brief: str, target: dict, requested: str | None) -> Effect:
    # The worker can request stronger proof on generic controls. It cannot
    # downgrade a payment indicated by the owner or the observed control.
    control = normalized(str(target.get("text") or ""))
    submitter = normalized(str(target.get("submitter") or ""))
    words = set(re.findall(r"\w+", brief.casefold()))
    action = set(re.findall(r"\w+", f"{control} {submitter}"))
    draft = "draft" in words and not words.isdisjoint({"save", "create"})
    if (requested == Effect.PAYMENT or "pay" in action or "pay" in words
            or ("payment" in action and "draft" not in action)
            or ("payment" in words and not draft)):
        return Effect.PAYMENT
    if draft or requested == Effect.DRAFT or {control, submitter} & {"save draft", "save as draft", "create draft"}:
        return Effect.DRAFT
    return Effect.RECORD


@dataclass(frozen=True)
class Receipt:
    row: str
    confirmed: bool


def confirms_effect(row: str, values: set[str], effect: Effect) -> bool:
    # Consume each submitted field once. A vendor called "Settled" cannot
    # double as a status, nor can a second row supply the missing status.
    cells = [cell.strip() for cell in row.split("|")]
    for value in values:
        cells.remove(value)
    statuses = [cell for cell in cells if not _RECORD_ID.fullmatch(cell)]
    if not statuses:
        return effect == Effect.RECORD
    if len(statuses) != 1:
        return False
    status = statuses[0]
    if label := _STATUS_LABEL.fullmatch(status):
        status = label[1].strip()
    if effect == Effect.PAYMENT:
        return status in {"paid", "settled", "captured"}
    if effect == Effect.DRAFT:
        return status == "draft"
    return status in _SETTLED


def has_conflicting_status(text: str, values: set[str], effect: Effect = Effect.RECORD) -> bool:
    if _FAILURE.search(text):
        return True
    # Leave submitted names out of the conservative language check. An unclassified page message
    # elsewhere is not enough to say a payment settled.
    residual = normalized(text)
    for value in values:
        residual = residual.replace(value, "")
    if any(not char.isascii() and char.isalpha() for char in residual):
        return True
    allowed = _SETTLED | {"draft"} if effect == Effect.DRAFT else _SETTLED
    if any(normalized(match[1]) not in allowed for match in _STATUS_LABEL.finditer(text)):
        return True
    for clause in re.split(r"(?<=[.!?])\s+", text):
        for match in _PAYMENT_LABEL.finditer(clause):
            status = normalized(match[1].rstrip(".!"))
            if (status not in _SETTLED and not _CONFIRMATION.search(match[0])
                    and not re.match(r"^(?:id|reference|receipt|method|details|amount|date|total|status)\b", status)):
                return True
    return False


def record_ids(text: str) -> set[str]:
    return {normalized(match[0]) for match in _RECORD_ID.finditer(text)}


EXPORT_STALL_SECONDS = 2.0
EXPORT_STALL_POLLS = 3


class DownloadCheck(IntEnum):
    OPTIONAL = 0
    NONEMPTY = 1
    POPULATED = 2  # The owner asked for data. A CSV template alone is insufficient.


class Unproven(IntEnum):
    NONE = 0
    SHOWN = 1  # the page showed the entry's result and nothing was sent
    SENT = 2  # something was sent, or the owner said to go on: no record of it was read


@dataclass(frozen=True)
class Entry:
    """What was entered in one turn, to tell the next one from a repeat."""

    site: tuple
    values: tuple[str, ...]  # in page order, including repeated letters or digits
    question: int | None


@dataclass
class Navigation:
    blocked: Blocked | None = None
    seen_pages: set[tuple[str, str, str]] = field(default_factory=set)
    listed: dict[int, tuple] = field(default_factory=dict)
    listed_url: str = ""
    submit_url: str | None = None
    watched_action: bool = False
    baseline_url: str = ""
    baseline_rows: set[str] = field(default_factory=set)
    effect: Effect = Effect.RECORD
    readback: Receipt | None = None
    submitted_values: set[str] = field(default_factory=set)
    receipt_document: tuple[float, str] | None = None
    form_complete: bool = False
    submit_site: str = ""
    needs_receipt: bool = False
    completed: tuple[tuple, str | int | None, frozenset[str]] | None = None
    submit_target: str | int | None = None
    handoff_unread: bool = False
    download_expected: bool = False
    populated_export: bool = False
    download_name: str | None = None
    eta: int | None = None
    unchanged_eta: int = 0
    export_sample: bool = True
    eta_since: float = 0.0
    filled: dict[str, str] = field(default_factory=dict)
    form_url: str = ""
    # An entry in a page that keeps its turns to itself, such as a guess in a game (see `watch_entry`).
    entry: str | None = None  # the token of the observer on the page
    entry_key: tuple = ()  # the page and control it was made with
    entry_made: Entry | None = None
    entry_filled: dict[str, str] = field(default_factory=dict)
    typed: str = ""  # single characters pressed since the last submission: a keyboard game has no field to read
    entry_before: str = ""  # the page's text just before it
    entries: set[Entry] = field(default_factory=set)  # bounded by this task's steps
    turn_based: bool = False  # the held submission is such an entry
    unproven: Unproven = Unproven.NONE  # how the entries before now were released without a record to prove them
    refusals: int = 0  # presses refused since the hold began, or since the owner last looked
    owner_asked: bool = False  # one check per task, whether requested by the worker or automatic
    owner_checked: bool = False  # the owner looked after the submission and tapped Done
    owner_key: tuple | None = None  # the page and control the owner let this run go on with

    @property
    def held(self) -> bool:
        """A submission's result is unknown, so nothing that could send it again is pressed."""
        return self.submit_url is not None or self.watched_action

    def page(self, url: str, text: str, *, next_page: bool = False) -> None:
        if not (match := _PAGE.search(text)):
            return
        fingerprint = (url, match[1], match[2])
        if next_page and fingerprint in self.seen_pages:
            self.blocked = Blocked.PAGE_CYCLE
        self.seen_pages.add(fingerprint)

    def export(self, text: str, now: float) -> None:
        if not self.export_sample:
            return
        self.export_sample = False
        if "export" not in text.lower() or not (match := _ETA.search(text)):
            self.eta = None
            self.unchanged_eta = 0
            return
        unit_seconds = 60 if match[2].lower().startswith("min") else 1
        eta = int(match[1]) * unit_seconds
        if eta != self.eta:
            self.eta_since, self.unchanged_eta = now, 0
        else:
            self.unchanged_eta += 1
        self.eta = eta
        if (self.unchanged_eta >= EXPORT_STALL_POLLS
                and now - self.eta_since >= max(EXPORT_STALL_SECONDS, unit_seconds)):
            self.blocked = Blocked.EXPORT_STALLED

    def begin_submit(self, url: str, baseline: object, target: str | int | None, *,
                     snapshot: dict | None = None, brief: str = "", requested: str | None = None) -> None:
        # In-memory guard for one run. Restarts, other tabs and shell/Python writes are outside it.
        self.submit_url = url
        self.watched_action = False
        self.submit_target = target
        self.readback = None
        self.needs_receipt = True
        self.entry, self.turn_based = None, False
        self.refusals, self.owner_checked = 0, False
        snapshot = snapshot or {}
        self.effect = submit_effect(brief, snapshot.get("target") or {}, requested)
        self.receipt_document = None
        self.form_complete = snapshot.get("prefilled_complete") is True
        self.submitted_values = {
            normalized(value) for value in snapshot.get("prefilled", [])
            if isinstance(value, str) and value.strip()
        } if self.form_complete else set()
        self.submit_site = urlsplit(url).hostname or ""
        self.baseline_url = ""
        self.baseline_rows.clear()
        if self.form_complete:
            self.submitted_values.update(normalized(value) for value in self.filled.values() if value.strip())
        if isinstance(baseline, dict) and baseline.get("complete") is True:
            history, rows = baseline.get("url"), baseline.get("rows")
            if (isinstance(history, str) and page_key(history)[:2] == page_key(url)[:2]
                    and page_key(history) != page_key(url) and isinstance(rows, list)
                    and len(rows) <= RECEIPT_ROWS and all(isinstance(row, str) for row in rows)):
                self.baseline_url = history
                self.baseline_rows = {receipt_row(row) for row in rows}
        target = snapshot.get("target") or {}
        self.entry_key = self.entry_place(url, target)
        self.entry_made = self.current_entry(url, snapshot)
        self.entry_filled, self.typed = dict(self.filled), ""
        self.turn_based = bool(
            target and self.effect == Effect.RECORD and requested is None and not self.baseline_url
            and target.get("method") in (None, "", "get", "dialog") and (self.form_complete or not target.get("hasForm"))
            and snapshot.get("entered", []) is not None and game_entry(brief, target)
        )

    @staticmethod
    def entry_place(url: str, target: dict) -> tuple:
        if target.get("submit_key"):
            return url, target["submit_key"], normalized(str(target.get("submitter") or ""))
        tag = target.get("tag")
        label = "" if tag in ("body", "html") else normalized(str(target.get("text") or ""))  # a page's text changes
        return url, tag, label

    def current_entry(self, url: str, snapshot: dict) -> Entry:
        # A form's current values replace our keystroke history. The same guess after a dialog
        # closes or a prefilled field stops needing input must still compare equal.
        if "entered" in snapshot:
            fields = snapshot["entered"] or []
        elif snapshot.get("prefilled_complete") is True:
            fields = snapshot.get("prefilled") or []
        else:
            fields = list(self.filled.values()) or [self.typed]
        values = tuple(" ".join(value.casefold().split()) for value in fields if isinstance(value, str))
        question = snapshot.get("question")
        return Entry(page_key(url)[:2], values if any(values) else (), question if type(question) is int and question > 0 else None)

    def note_key(self, key: str) -> None:
        if key.casefold() == "backspace":
            self.typed = self.typed[:-1]
        elif len(key) == 1 and key.isalnum():
            self.typed = (self.typed + key)[-160:]

    def repeats_entry(self, url: str, snapshot: dict, *, submits: bool) -> bool:
        """Check earlier guesses too. Another selector or an intervening guess does not permit a repeat."""
        if not submits or not self.entries:
            return False
        new = self.current_entry(url, snapshot)
        for entry in self.entries:
            if new.site != entry.site:
                continue
            if not new.values:
                return self.unproven == Unproven.SENT
            # A true/false quiz can have the same answer twice. Require a different,
            # explicit question number and never apply this exception after a possible write.
            if (self.unproven == Unproven.SHOWN and entry.question and new.question
                    and entry.question != new.question):
                continue
            if new.values == entry.values:
                return True
        return False

    def watch_entry(self, token: str, before: str) -> None:
        self.entry, self.entry_before = token, before

    def settle_entry(self, probe: dict | None) -> float:
        """Release the hold once the page itself shows the entry is over: it stayed on the same document, no write was
        seen to leave it, and it reacted to the entry or, watched for longer, ignored one whose values are known. Only
        the owner can let a run go on past an entry that was sent somewhere, and then only while the page reacts, every
        write was answered and the values are known. What was entered is remembered, so the same entry is refused even
        if a write went unseen. Returns the seconds still to watch, 0 once there is nothing to wait for."""
        facts = (probe or {}).get("entry")
        if self.entry is None or not self.turn_based or not isinstance(facts, dict):
            return 0
        elapsed = facts.get("elapsed")
        if (type(elapsed) not in (int, float) or not 0 <= elapsed < float("inf") or facts.get("intact") is not True
                or any(type(facts.get(k)) is not int or facts[k] < 0 for k in ("writes", "open", "unseen", "failed"))
                or any(type(facts.get(k)) is not bool for k in ("changed", "frames", "unsettled"))):
            self.entry = None
            return 0
        quiet = facts.get("writes") == 0 and facts.get("frames") is False
        known = self.entry_made is not None and bool(self.entry_made.values)
        approved = known and self.owner_key == self.entry_key
        if facts.get("unseen") != 0 or facts.get("failed") != 0 or not (quiet or approved):
            self.entry = None  # a write cannot be taken back: there is nothing more to learn by watching
            return 0
        changed = facts.get("changed") is True
        if facts.get("unsettled") is not False or not (changed or quiet and known):
            return max(0, ENTRY_SECONDS - elapsed)
        if elapsed < (needed := ENTRY_SECONDS if changed else IGNORED_SECONDS):
            return needed - elapsed
        if facts.get("open") == 0:
            self.release_entry(Unproven.SHOWN if quiet else Unproven.SENT)
        return 0

    def release_entry(self, unproven: Unproven) -> None:
        if self.entry_made is not None:
            self.entries.add(self.entry_made)
        self.unproven = max(self.unproven, unproven)
        self.submit_url, self.watched_action, self.needs_receipt = None, False, False
        self.entry, self.refusals = None, 0
        # A value filled for the next entry stays; the ones this entry used must not be put back on the page.
        self.filled = {field: value for field, value in self.filled.items() if self.entry_filled.get(field) != value}

    def owner_looked(self) -> None:
        self.handoff_unread = True
        self.refusals = 0
        self.owner_checked = self.held

    def page_read(self, url: str) -> None:
        """The page was read. After the owner checked an entry, the run may go on from what it shows. Any other
        submission stays held: a form's fate is proved by its record, not by a tap on Done."""
        self.handoff_unread = False
        if (url and self.owner_checked and self.held and self.turn_based and url == self.submit_url
                and self.entry_made is not None and self.entry_made.values):
            self.owner_key = self.entry_key
            self.release_entry(Unproven.SENT)
        self.owner_checked = False

    def shows_result(self, evidence: str, page: str) -> bool:
        """Whether `evidence` is on the page now, was not there before the last entry and does not report a failure."""
        snippet = normalized(evidence.removeprefix("- ").strip())
        return (4 <= len(snippet) <= 500 and snippet in normalized(page) and snippet not in normalized(self.entry_before)
                and not _FAILURE.search(evidence))

    def receipt_page(self, landed: str) -> bool:
        return bool(self.baseline_url and landed and page_key(landed) == page_key(self.baseline_url))

    def receipt(self, landed: str, text: str, landing: dict | None) -> Receipt | None:
        if not self.receipt_page(landed) or not self.form_complete or not self.submitted_values:
            return None
        landing = landing or {}
        query = parse_qsl(urlsplit(landed).query, keep_blank_values=True)
        document = document_identity(landing)
        if (landing.get("active_submit") is not False or landing.get("frames_verified") is not True
                or landing.get("failure_text") is not False or document is None
                or page_key(document[1]) != page_key(landed)
                or type(landing.get("http_status")) is not int or not 200 <= landing["http_status"] < 300
                or len(text) >= 8000 or _ERROR.search(text)
                or has_conflicting_status(text, self.submitted_values, self.effect)
                or any(key.casefold() == "error" or key.casefold() in ("status", "payment_status")
                       and value.casefold() not in _SETTLED for key, value in query)):
            return None
        rows = landing.get("records")
        if not isinstance(rows, list) or len(rows) > RECEIPT_ROWS:
            return None
        known_ids = set().union(*(record_ids(row) for row in self.baseline_rows))
        candidates = set()
        for row in rows:
            if not isinstance(row, str):
                continue
            ids = record_ids(row)
            candidate = normalized(row)
            if (len(ids) == 1 and not ids & known_ids and receipt_row(row) not in self.baseline_rows
                    and self.submitted_values <= {field.strip() for field in candidate.split("|")}):
                candidates.add(candidate)
        if len(candidates) != 1:
            return None
        row = candidates.pop()
        return Receipt(row, confirms_effect(row, self.submitted_values, self.effect))

    def observe_receipt(self, landed: str, text: str, *, landing: dict | None = None) -> None:
        if self.submit_url is None:
            return
        self.readback = self.receipt(landed, text, landing)
        if self.readback and self.readback.confirmed:
            self.receipt_document = document_identity(landing)
            self.completed = (page_key(self.submit_url)[:3], self.submit_target, frozenset(self.submitted_values))
            self.submit_url = None
            self.filled.clear()

    def cancel_undispatched(self) -> None:
        self.entry = None
        self.submit_url = None
        self.needs_receipt = False

    def repeats_completed(self, url: str, target: str | int | None) -> bool:
        if self.completed is None:
            return False
        key, previous_target, values = self.completed
        current = frozenset(normalized(v) for v in self.filled.values() if v.strip())
        ambiguous = not isinstance(target, str) or not isinstance(previous_target, str)
        return page_key(url)[:3] == key and (ambiguous or target == previous_target) and (not current or current == values)

    def pending_problem(self) -> Blocked | None:
        if self.watched_action or self.submit_url is not None and not self.baseline_url:
            return Blocked.SUBMITTED_UNCONFIRMED
        if self.blocked:
            return self.blocked
        if self.handoff_unread:
            return Blocked.HANDOFF_UNVERIFIED
        if self.submit_url is not None:
            return Blocked.SUBMIT_UNVERIFIED
        return None

    def submit_problem(self) -> Blocked:
        return Blocked.SUBMIT_UNVERIFIED if self.baseline_url else Blocked.SUBMITTED_UNCONFIRMED

    def requires_content(self, path: str) -> DownloadCheck:
        artifact = PurePosixPath(path)
        if self.download_name and artifact.name != self.download_name:
            return DownloadCheck.OPTIONAL
        if self.populated_export:
            return DownloadCheck.POPULATED
        if artifact.suffix.lower() in {".csv", ".tsv", ".xlsx", ".xls", ".pdf", ".json", ".zip"}:
            return DownloadCheck.NONEMPTY
        return DownloadCheck.OPTIONAL

    def finish_problem(self, evidence: str, files: list[str] | None = None) -> Blocked | None:
        if problem := self.pending_problem():
            return problem
        if self.needs_receipt:
            snippet = normalized(evidence.removeprefix("- ").strip())
            if (not self.readback or not self.readback.confirmed or not 8 <= len(snippet) <= 500
                    or snippet not in self.readback.row
                    or not all(includes(snippet, value) for value in self.submitted_values)):
                return Blocked.SUBMIT_UNVERIFIED
        if (self.download_expected or self.download_name) and not any(
            not self.download_name or PurePosixPath(path).name == self.download_name for path in (files or [])
        ):
            return Blocked.DOWNLOAD_MISSING
        return None


def message(reason: Blocked, site: str = "") -> str:
    if reason == Blocked.SUBMITTED_UNCONFIRMED and site:
        return f"Blocked [{reason}]. I tried to submit the form, but I couldn't confirm it saved. Check the record or its status on {site} before trying again."
    return f"Blocked [{reason}]. {_MESSAGES[reason]}"


def what_was_sent(effect: Effect) -> str:
    return {Effect.PAYMENT: "a payment", Effect.DRAFT: "a draft"}.get(effect, "a form or entry")


def refusal(state: Navigation, page: str) -> str:
    """A press refused while a submission is held: whose rule it is, what the page shows, and what to do instead."""
    site = state.submit_site or "this site"
    reason = Blocked.SUBMITTED_UNCONFIRMED if state.watched_action else state.submit_problem()
    shown = " ".join(page.split())
    seen = (f'The page still answers. It shows: "{shown[:400]}{"…" if len(shown) > 400 else ""}"' if shown
            else "The page could not be read just now.")
    if state.owner_checked:
        step = "The owner has looked at it. Call read_page before anything else."
    elif state.baseline_url:
        step = (f"Next: browse {state.baseline_url} and look for the new record. If it is there, finish with that line as "
                "evidence. If it is not, finish with outcome partial or blocked.")
    else:
        step = ("Next: call read_page and compare it with what you entered, and browse the site's own history or status page "
                "if it has one. If nothing shows the result, call handoff so the owner can check, or finish with outcome "
                "partial or blocked.")
    return (f"Blocked [{reason}]. Not pressed ({state.refusals} of {HELD_LIMIT}). You already tried to submit "
            f"{what_was_sent(state.effect)} on {site} and its result is not confirmed, so Dom holds clicks, Enter and Space "
            "to avoid sending it twice. Another key, "
            f"selector, tab or login does not lift it. {seen} {step}")


def hint(state: Navigation) -> str:
    """The line under every result while a submission is held."""
    if state.baseline_url:
        return "Verify the saved record on the site's read-only history or details page before finishing."
    if state.entry is not None:
        return ("Your entry is not confirmed yet. Do not make the same one again. Call read_page: if it shows the result, go "
                "on with the next entry, and Dom checks the page first. If that was the last one, finish and "
                "quote the new line that shows the result as evidence.")
    return ("The submission could not be confirmed. Do not submit it again. Reading, scrolling and browse still work; "
            "clicks, Enter and Space are held by Dom.")


def owner_check(state: Navigation, page: str) -> str:
    """The reason on the owner's card, in Dom's own words: the worker's guess at what went wrong is not a fact."""
    site = state.submit_site or "a site"
    return (f"I tried to submit {what_was_sent(state.effect)} on {site} once and can't confirm it went through. "
            + ("The page still responds. " if page else "")
            + "I haven't sent it again. Check the page, then tap Done.")


REPEATED = ("Blocked: not pressed. This is the entry you already made here, and the site finished with it. Read the page "
            "and make a different entry, or finish with what it shows.")
OWNER_LOOKED = ("The owner looked at the page after your submission and tapped Done. Call read_page now and go by what it "
                "shows, not by what you expect. Do not make the same submission again. ")
LOOKED_ENTRY = "Read the same game page. Only try a different entry if Dom lifts the hold."
LOOKED_FORM = "Clicks stay held for this submission: finish with what the page or the site's records show."

# The evaluate endpoint has a 4 KiB response cap. Only inspect named targets and
# never return credentials or arbitrary document HTML.
def target_expression(selector: str | int | None, fields: list[str], *, expected_url: str, baseline: bool = False,
                      watch: tuple[str, bool] | None = None) -> str:
    if watch is not None and watch[0].startswith(ENTRY):
        return entry_expression(*watch, expected_url=expected_url)
    return f"""(async () => {{
      if (location.href !== {json.dumps(expected_url)}) return null;
      const selector = {json.dumps(selector)};
      const fields = {json.dumps(fields[:8])};
      const query = (s) => {{ try {{ return document.querySelector(s); }} catch {{ return null; }} }};
      const el = selector === null ? document.activeElement : typeof selector === 'number'
        ? document.querySelectorAll('a, button, input, select, textarea, [role="button"]')[selector]
        : query(selector);
      const form = el?.form || el?.closest('form');
      const group = el?.closest('form, dialog, [role=dialog], [role=banner]');
      // Pressing Enter in a text field uses the first submit button in tree order.
      const controls = form ? Array.from(form.elements).slice(0, 40) : [];
      const submitter = !form ? null : el.type === 'submit' ? el :
        el.localName === 'input' ? controls.find(field => field.type === 'submit') : null;
      const submitLabel = submitter && (submitter.innerText || submitter.getAttribute('aria-label') || submitter.value || '');
      const describe = (el) => el ? {{
        tag: el.localName.slice(0, 40), role: (el.getAttribute('role') || '').slice(0, 48),
        type: (el.type || '').slice(0, 48), text: (el.innerText || el.getAttribute('aria-label') || el.value && el.type === 'submit' && el.value || '').slice(0, 120),
        href: (el.getAttribute('href') || '').slice(0, 200),
        placeholder: (el.getAttribute('placeholder') || '').slice(0, 80),
        download: el.getAttribute('download')?.slice(0, 120) ?? null,
        search: Boolean(form?.closest('[role=search]') || form?.querySelector('input[type=search]')),
        consent: /cookie|consent|privacy preferences/i.test(
          (group?.id || '') + ' ' + (group?.getAttribute('aria-label') || '')),
        hasForm: Boolean(form), invalid: Boolean(form?.querySelector(':invalid')),
        script_submit: Boolean(form && (el.onclick || form.onsubmit && ['submit', 'image'].includes(el.type))),
        read_form: /(?:^|\\/)(?:search|filter|sort)(?:[/?#-]|$)/i.test(form?.getAttribute('action') || ''),
        method: (submitter?.getAttribute('formmethod') || el.getAttribute('formmethod') ||
                 form?.getAttribute('method') || '').toLowerCase().slice(0, 12),
        ...(submitter ? {{
          submitter: submitLabel.slice(0, 120),
          submit_key: [Array.prototype.indexOf.call(document.forms, form), controls.indexOf(submitter),
                       form.id.slice(0, 48), submitter.id.slice(0, 48)].join(':'),
        }} : {{}}),
      }} : null;
      const values = fields.map((key) => {{
        const field = query(key);
        if (!field || !('value' in field) || /^(password|hidden)$/i.test(field.type)) return null;
        return field.value.length <= 160 ? field.value : null;
      }});
      const result = {{href: location.href.slice(0, 256), target: describe(el), values}};
      const encoder = new TextEncoder();
      const size = (value) => encoder.encode(JSON.stringify(value)).length;
      const visible = (element) => element.getClientRects().length > 0 &&
        element.ownerDocument.defaultView.getComputedStyle(element).visibility === 'visible';
      let examined = 0;
      let remainingText = 32000;
      let readable = true;
      let failed = false;
      const inspect = (doc, depth) => {{
        const text = doc.body?.innerText || '';
        failed ||= text.length > remainingText || new RegExp({json.dumps(_FAILURE.pattern)}, 'i').test(text.slice(0, remainingText));
        remainingText = Math.max(0, remainingText - text.length);
        const controls = doc.querySelectorAll('button, input[type=submit], input[type=image], input[type=button], [role=button]');
        let active = controls.length > 160 || Array.from(controls).slice(0, 160).some((control) => {{
          if (control.matches(':disabled, [aria-disabled="true"]') || !visible(control)) return false;
          const owner = control.form || control.closest('form');
          const group = control.closest('dialog, [role=dialog], [role=banner]');
          const labels = [owner, group].map((el) => (el?.id || '') + ' ' + (el?.getAttribute('aria-label') || '')).join(' ');
          const method = (control.getAttribute('formmethod') || owner?.getAttribute('method') || '').toLowerCase();
          const label = control.innerText?.trim() || control.value?.trim() || control.getAttribute('aria-label') || '';
          if (method === 'post' || owner?.onsubmit || control.onclick) return true;
          if (method === 'get' || owner?.closest('[role=search]') || owner?.querySelector('input[type=search]') ||
              /cookie|consent|privacy preferences/i.test(labels) ||
              (owner && !method && /\\b(?:search|filter(?:s|ing)?|sort(?:ing)?)\\b/i.test(label))) return false;
          return !/^(?:close|dismiss|back|cancel|print)$/i.test(label) ||
            Boolean(owner && ['submit', 'image'].includes(control.type));
        }});
        const frames = doc.querySelectorAll('iframe, frame');
        if (frames.length > 8 || (depth >= 2 && frames.length)) readable = false;
        else for (const frame of Array.from(frames).filter(visible)) {{
          if (++examined > 8) {{ readable = false; break; }}
          try {{
            const nested = frame.contentDocument;
            if (!nested?.body || nested.readyState !== 'complete') readable = false;
            else if (inspect(nested, depth + 1)) active = true;
          }} catch {{ readable = false; }}
        }}
        return active;
      }};
      result.active_submit = inspect(document, 0);
      result.frames_verified = readable;
      result.failure_text = failed;
      const recordRows = (doc) => {{
        const nodes = doc.querySelectorAll('li, tr');
        if (nodes.length > {RECEIPT_ROWS}) return null;
        const rows = [];
        for (const node of nodes) {{
          if (node.querySelector('li, tr')) return null;
          const text = node.localName === 'tr' ? Array.from(node.cells).map(cell => cell.textContent).join(' | ') : node.textContent;
          const value = text.trim().replace(/\\s+/g, ' ');
          if (size(value) > {RECEIPT_ROW_BYTES}) return null;
          if (value) rows.push(value);
        }}
        return rows;
      }};
      if (!el || selector === null) result.records = recordRows(document);
      const nav = performance.getEntriesByType('navigation')[0];
      result.http_status = nav?.responseStatus ?? null;
      result.time_origin = performance.timeOrigin;
      result.navigation_url = nav?.name?.length <= 512 ? nav.name : null;
      const watch = {json.dumps(watch)};
      if (watch) {{
        const [token, start] = watch;
        const key = "dom:submit-observation";
        const dispose = Symbol.for(key);
        try {{
          if (start) {{
            window[dispose]?.();
            sessionStorage.setItem(key, token + ":unknown");
            let nativeSubmit;
            const trackSubmit = (event) => {{ if (event.target === form) nativeSubmit = event; }};
            const trackNavigation = () => {{
              if (nativeSubmit && !nativeSubmit.defaultPrevented &&
                  sessionStorage.getItem(key) === token + ":unknown")
                sessionStorage.setItem(key, token + ":native-get");
            }};
            document.addEventListener('submit', trackSubmit, true);
            window.addEventListener('pagehide', trackNavigation);
            const seen = (method) => {{
              if (!['GET', 'HEAD', 'OPTIONS'].includes(String(method || 'GET').toUpperCase())) {{
                try {{
                  if (sessionStorage.getItem(key)?.startsWith(token + ":")) sessionStorage.setItem(key, token + ":write");
                }} catch {{}}
              }}
            }};
            const fetchBefore = window.fetch;
            const openBefore = XMLHttpRequest.prototype.open;
            const sendBefore = XMLHttpRequest.prototype.send;
            const methods = new WeakMap();
            function fetchObserved(input, init) {{
              seen(init?.method ?? (input instanceof Request ? input.method : 'GET'));
              return Reflect.apply(fetchBefore, this, arguments);
            }}
            function openObserved(method) {{
              methods.set(this, method);
              return Reflect.apply(openBefore, this, arguments);
            }}
            function sendObserved() {{
              seen(methods.get(this));
              return Reflect.apply(sendBefore, this, arguments);
            }}
            const restore = () => {{
              document.removeEventListener('submit', trackSubmit, true);
              window.removeEventListener('pagehide', trackNavigation);
              if (window.fetch === fetchObserved) window.fetch = fetchBefore;
              if (XMLHttpRequest.prototype.open === openObserved) XMLHttpRequest.prototype.open = openBefore;
              if (XMLHttpRequest.prototype.send === sendObserved) XMLHttpRequest.prototype.send = sendBefore;
              if (window[dispose] === restore) delete window[dispose];
            }};
            window[dispose] = restore;
            setTimeout(restore, 1200);
            window.fetch = fetchObserved;
            XMLHttpRequest.prototype.open = openObserved;
            XMLHttpRequest.prototype.send = sendObserved;
            result.write_observer = "ready";
          }} else {{
            window[dispose]?.();
            const observation = sessionStorage.getItem(key);
            if (observation?.startsWith(token + ":")) {{
              result.write_observer = observation.slice(token.length + 1);
              sessionStorage.removeItem(key);
            }}
          }}
        }} catch {{}}
      }}
      if (size(result) > 3800) return null;
      if (!{json.dumps(baseline)}) return result;
      if (form) {{
        const prefilled = [];
        // Only a game needs the ordered visible values, including unnamed boxes.
        // They are never evidence that an ordinary form was saved.
        const game = new RegExp({json.dumps(_GAME_CONTROL.pattern)}, 'i').test(
          [result.target.text, result.target.placeholder, result.target.submitter].join(' '));
        let entered = game && (!submitter || submitLabel.length <= 120 && !submitter.matches(':disabled') &&
          !submitter.hasAttribute('formaction')) && !form.querySelector('input[type=image]') ? [] : null;
        const implicitSubmitter = el?.matches('input:not([type=submit], [type=image])') &&
          controls.some(field => field.name && field.type === 'submit' && !field.matches(':disabled'));
        let complete = form.elements.length <= 40 && el?.type !== 'image' && !implicitSubmitter;
        for (const field of controls) {{
          if (field.matches(':disabled') ||
              (/^(checkbox|radio)$/i.test(field.type) && !field.checked) ||
              (/^(submit|image)$/i.test(field.type) && field !== el) ||
              /^(button|reset)$/i.test(field.type)) continue;
          const box = entered && field.matches('input, textarea, select') &&
            !/^(hidden|image|submit)$/i.test(field.type) && visible(field);
          if (!field.name && !box) continue;
          if (!field.matches('input, textarea, select, button') ||
              /^(password|file|image)$/i.test(field.type) ||
              /(?:^|\\s)(?:current-password|new-password|one-time-code|cc-)/i.test(field.autocomplete || '') ||
              /password|secret|token|csrf|credential|passcode|\\botp\\b/i.test(
                [field.name, field.id, field.getAttribute('aria-label'), field.placeholder].join(' '))) {{
            if (field.name) complete = false;
            entered = null;
            continue;
          }}
          const captured = field.localName === 'select'
            ? Array.from(field.selectedOptions).filter(option => !option.matches(':disabled')).map(option => option.value)
            : [field.value];
          if (box) {{
            if (entered.length + captured.length > 8 || size([...entered, ...captured]) > 550 ||
                captured.some(value => size(value) > 100)) entered = null;
            else entered.push(...captured);
          }}
          if (!field.name) continue;
          if (field.hasAttribute('dirname') || captured.some(value => !value.trim() || size(value) > 100) ||
              prefilled.length + captured.length > 8 || size([...prefilled, ...captured]) > 550) {{
            complete = false;
            continue;
          }}
          prefilled.push(...captured);
        }}
        result.prefilled = prefilled;
        result.prefilled_complete = complete;
        if (game) {{
          result.entered = complete ? entered : null;
          if (entered && form.querySelector('input[type=radio]')) {{
            const questions = Array.from((document.body?.innerText || '').slice(0, 8192)
              .matchAll(/^\\s*Question\\s+(\\d{{1,4}})\\b/gim));
            if (questions.length === 1) result.question = Number(questions[0][1]);
          }}
        }}
      }}
      if (size(result) > 3800) return null;
      if (watch) return result;
      const link = Array.from(document.links).slice(0, 80).find((a) =>
        a.origin === location.origin && /^https?:$/.test(a.protocol) &&
        /^(?:saved records|(?:view )?(?:payment |order |record )?history|view records)$/i.test(a.textContent.trim()));
      if (!link) return result;
      try {{
        const response = await fetch(link.href, {{redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(2500)}});
        if (!response.ok || !response.headers.get('content-type')?.startsWith('text/html')) return result;
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let body = '', bytes = 0;
        for (;;) {{
          const {{done, value}} = await reader.read();
          if (done) break;
          bytes += value.length;
          if (bytes > 32768) {{ await reader.cancel(); return result; }}
          body += decoder.decode(value, {{stream: true}});
        }}
        const doc = new DOMParser().parseFromString(body + decoder.decode(), 'text/html');
        if (link.href.length > 256) return result;
        const rows = recordRows(doc);
        if (!rows || !doc.querySelector('ul, ol, table') || doc.querySelector('form, script, iframe, frame') ||
            new RegExp({json.dumps(_FAILURE.pattern)}, 'i').test(doc.body?.textContent || '')) return result;
        const record = {{url: link.href, rows, complete: true}};
        if (size(result) + size(record) >= 3750 && result.entered) result.entered = null;
        if (size(result) + size(record) < 3750) result.baseline = record;
      }} catch {{}}
      return result;
    }})()"""


def entry_expression(token: str, start: bool, *, expected_url: str) -> str:
    """Watch an in-page entry from just before the press (`start`), then say what the page did. The observer lives in the
    document, so a page that navigated or reloaded has none and the entry stays held. A request the page made past it,
    through a function it had kept from before, shows in the resource timeline once its answer was read. One whose
    answer is never read stays unseen: that is why the same entry is refused whatever this says (`repeats_entry`)."""
    return f"""(() => {{
      if (location.href !== {json.dumps(expected_url)}) return null;
      const key = Symbol.for("dom:entry");
      const token = {json.dumps(token)};
      const result = {{href: location.href.slice(0, 256), time_origin: performance.timeOrigin}};
      if (!{json.dumps(start)}) {{
        const current = window[key];
        const facts = current?.token === token ? current.final || current.report() : null;
        result.entry = facts;
        if (facts && (!facts.intact || facts.failed || facts.unseen ||
            (!facts.open && !facts.unsettled && facts.elapsed >= (facts.changed ? {ENTRY_SECONDS} : {IGNORED_SECONDS})))) {{
          current.stop();
        }}
        return result;
      }}
      window[key]?.stop();
      const look = () => (document.body?.innerText || '') + ' ' +
        Array.from(document.querySelectorAll('[aria-label]')).slice(0, 400).map((el) => el.getAttribute('aria-label')).join(' ');
      const plain = (text) => text.slice(0, 64000).replace(/\\b\\d{{1,2}}(?::\\d{{2}}){{1,2}}\\b/g, '').replace(/\\s+/g, ' ').trim();
      const waiting = (text) => (text.match(new RegExp({json.dumps(_UNSETTLED)}, 'gi')) || []).length;
      const before = look();
      const at = performance.now();
      let writes = 0, open = 0, failed = 0, overflow = false;
      const known = new Map(), seen = new Map(), undo = [], intact = [];
      const note = (map, url) => {{
        if (overflow) return;
        try {{
          const name = new URL(url, document.baseURI);
          name.hash = '';
          if (name.href.length > 4096 || map.size >= 256) {{ overflow = true; return; }}
          map.set(name.href, (map.get(name.href) || 0) + 1);
        }} catch {{ overflow = true; }}
      }};
      const isWrite = (method) => !['GET', 'HEAD', 'OPTIONS'].includes(String(method || 'GET').toUpperCase());
      const wrap = (owner, name, call) => {{
        const original = owner?.[name];
        if (typeof original !== 'function') return;
        const wrapped = function () {{ return call.call(this, () => Reflect.apply(original, this, arguments), arguments); }};
        owner[name] = wrapped;
        intact.push(() => owner[name] === wrapped);
        undo.push(() => {{ if (owner[name] === wrapped) owner[name] = original; }});
      }};
      // Restore these hooks even when the task ends or a page moves before the next probe.
      let observer, timer;
      const submitted = (event) => setTimeout(() => {{ if (!event.defaultPrevented) writes += 1; }}, 0);
      const stop = () => {{
        clearTimeout(timer);
        window.removeEventListener('pagehide', stop);
        window.removeEventListener('submit', submitted, true);
        observer?.disconnect();
        for (const restore of undo) restore();
        known.clear();
        seen.clear();
        if (window[key]?.token === token) delete window[key];
      }};
      // Model calls can outlast the observer. Restore every hook on time, but
      // let the next probe consume a completed observation once on this document.
      timer = setTimeout(() => {{
        const current = window[key];
        if (current?.token !== token) return;
        let last;
        try {{ last = current.report(); }} finally {{ stop(); }}
        if (!last.intact || last.open || last.failed || last.unseen || last.unsettled ||
            last.elapsed < (last.changed ? {ENTRY_SECONDS} : {IGNORED_SECONDS})) return;
        const clear = () => {{
          window.removeEventListener('pagehide', clear);
          if (window[key]?.token === token) delete window[key];
        }};
        window[key] = {{token, final: last, stop: clear}};
        window.addEventListener('pagehide', clear, {{once: true}});
      }}, 30000);
      window.addEventListener('pagehide', stop, {{once: true}});
      const answered = (ok) => {{ open -= 1; if (!ok) failed += 1; }};
      wrap(window, 'fetch', (send, [input, init]) => {{
        const request = input instanceof Request ? input : null;
        note(known, request ? request.url : input);
        const answer = send();
        if (isWrite(init?.method ?? request?.method)) {{
          writes += 1;
          open += 1;
          Promise.resolve(answer).then((response) => answered(response.ok || response.type === 'opaque'), () => answered(false));
        }}
        return answer;
      }});
      const requests = new WeakMap();
      wrap(XMLHttpRequest.prototype, 'open', function (send, [method, url]) {{
        requests.set(this, [method, url]);
        return send();
      }});
      wrap(XMLHttpRequest.prototype, 'send', function (send) {{
        const [method, url] = requests.get(this) || ['POST', ''];
        note(known, url);
        if (isWrite(method)) {{
          writes += 1;
          open += 1;
          this.addEventListener('loadend', () => answered(this.status >= 200 && this.status < 300), {{once: true}});
        }}
        return send();
      }});
      for (const [owner, name] of [[Navigator, 'sendBeacon'], [HTMLFormElement, 'submit'], [window.WebSocket, 'send'],
                                   [window.RTCDataChannel, 'send'], [window.Worker, 'postMessage'],
                                   [window.ServiceWorker, 'postMessage']]) {{
        wrap(owner?.prototype, name, (send, [url]) => {{
          writes += 1;
          if (name === 'sendBeacon') note(known, url);
          return send();
        }});
      }}
      window.addEventListener('submit', submitted, true);
      const loads = ['img', 'image', 'css', 'link', 'script', 'font', 'audio', 'video', 'track', 'input', 'icon'];
      const record = (entries) => {{
        for (const entry of entries) if (entry.startTime >= at && !loads.includes(entry.initiatorType)) note(seen, entry.name);
      }};
      observer = new PerformanceObserver((list) => record(list.getEntries()));
      observer.observe({{type: 'resource'}});
      window[key] = {{
        token,
        stop,
        report: () => {{
          record(observer.takeRecords());
          const now = look();
          return {{
            elapsed: (performance.now() - at) / 1000, writes, open, failed, intact: !overflow && intact.every((check) => check()),
            unseen: Array.from(seen).filter(([url, count]) => count > (known.get(url) || 0)).length,
            changed: plain(now) !== plain(before),
            unsettled: waiting(now) > waiting(before) || Boolean(document.querySelector('[aria-busy="true"]')),
            frames: Boolean(document.querySelector('iframe, frame, object, embed')),
          }};
        }},
      }};
      result.entry = "ready";
      return result;
    }})()"""
