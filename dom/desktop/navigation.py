"""Bounded observations for the owner's browser task."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum


class Blocked(StrEnum):
    PAGE_CYCLE = "page_cycle"
    FIELD_NOT_RETAINED = "field_not_retained"
    SUBMIT_UNVERIFIED = "submit_unverified"
    EXPORT_STALLED = "export_stalled"
    HANDOFF_TIMEOUT = "handoff_timeout"
    DOWNLOAD_MISSING = "download_missing"


_MESSAGES = {
    Blocked.PAGE_CYCLE: "Pagination returned to a page already visited.",
    Blocked.FIELD_NOT_RETAINED: "The page did not keep a form value after it was filled.",
    Blocked.SUBMIT_UNVERIFIED: "The submission could not be verified in the site's saved records. Check there before retrying.",
    Blocked.EXPORT_STALLED: "The export stopped reporting progress.",
    Blocked.HANDOFF_TIMEOUT: "The owner handoff timed out.",
    Blocked.DOWNLOAD_MISSING: "The requested download was not available.",
}
_PAGE = re.compile(r"(?im)^\s*(?:#+\s*)?page\s+(\d+)\s+of\s+(\d+)\b")
_NEXT = re.compile(r"\b(?:next|more)\b", re.I)
_WRITE = re.compile(r"\b(?:submit|save|confirm|send|place order|pay)\b", re.I)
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


def indexed_targets(items: object) -> dict[int, tuple]:
    if not isinstance(items, list):
        return {}
    return {
        item["index"]: target_identity(item)
        for item in items[:80] if isinstance(item, dict) and type(item.get("index")) is int
    }


def is_submit(element: dict) -> bool:
    if element.get("tag") == "a":
        return False
    return (str(element.get("type", "")).lower() == "submit"
            or bool(_WRITE.search(str(element.get("text", "")))))


def is_next(element: dict) -> bool:
    return bool(_NEXT.search(str(element.get("text", ""))))


@dataclass
class Navigation:
    blocked: Blocked | None = None
    seen_pages: set[tuple[str, str, str]] = field(default_factory=set)
    listed: dict[int, tuple] = field(default_factory=dict)
    listed_url: str = ""
    submit_url: str | None = None
    readback: str = ""
    eta: int | None = None
    unchanged_eta: int = 0
    export_sample: bool = True
    filled: dict[str, str] = field(default_factory=dict)
    form_url: str = ""

    def page(self, url: str, text: str, *, next_page: bool = False) -> None:
        if not (match := _PAGE.search(text)):
            return
        fingerprint = (url, match[1], match[2])
        if next_page and fingerprint in self.seen_pages:
            self.blocked = Blocked.PAGE_CYCLE
        self.seen_pages.add(fingerprint)

    def export(self, text: str) -> None:
        if not self.export_sample:
            return
        self.export_sample = False
        if "export" not in text.lower() or not (match := _ETA.search(text)):
            self.eta = None
            self.unchanged_eta = 0
            return
        eta = int(match[1]) * (60 if match[2].lower().startswith("min") else 1)
        self.unchanged_eta = self.unchanged_eta + 1 if self.eta is not None and eta >= self.eta else 0
        self.eta = eta
        if self.unchanged_eta >= 2:
            self.blocked = Blocked.EXPORT_STALLED

    def finish_problem(self, evidence: str) -> Blocked | None:
        if self.blocked:
            return self.blocked
        if self.submit_url is not None and not (
            8 <= len(evidence) <= 500 and evidence in self.readback.splitlines()
            and all(value in evidence for value in self.filled.values() if value)
        ):
            return Blocked.SUBMIT_UNVERIFIED
        return None


def message(reason: Blocked) -> str:
    return f"Blocked [{reason}]. {_MESSAGES[reason]}"
