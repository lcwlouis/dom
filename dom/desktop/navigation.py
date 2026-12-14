"""Bounded observations for the owner's browser task."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlsplit
from dataclasses import dataclass, field
from enum import StrEnum


class Blocked(StrEnum):
    PAGE_CYCLE = "page_cycle"
    FIELD_NOT_RETAINED = "field_not_retained"
    SUBMIT_UNVERIFIED = "submit_unverified"
    EXPORT_STALLED = "export_stalled"
    HANDOFF_UNVERIFIED = "handoff_unverified"
    DOWNLOAD_MISSING = "download_missing"


_MESSAGES = {
    Blocked.PAGE_CYCLE: "Pagination returned to a page already visited.",
    Blocked.FIELD_NOT_RETAINED: "The page did not keep a form value after it was filled.",
    Blocked.SUBMIT_UNVERIFIED: "The submission could not be verified in the site's saved records. Check there before retrying.",
    Blocked.EXPORT_STALLED: "The export stopped reporting progress.",
    Blocked.HANDOFF_UNVERIFIED: "The browser page was not checked after the handoff.",
    Blocked.DOWNLOAD_MISSING: "The requested download was not available.",
}
_PAGE = re.compile(r"(?im)^\s*(?:#+\s*)?page\s+(\d+)\s+of\s+(\d+)\b")
_NEXT = re.compile(r"^(?:next(?: page)?\b|[›»→]$)", re.I)
_WRITE = re.compile(r"\b(?:submit|save|confirm|send|place order|pay|create|post|apply|continue)\b", re.I)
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
    text = str(element.get("text", ""))
    if (element.get("search") or element.get("consent") or text.strip().casefold() == "search"
            or re.search(r"\b(?:cookie|consent|privacy preferences)\b", text, re.I)
            or element.get("tag") == "a" and element.get("role") != "button"):
        return False
    return (element.get("type") == "submit" and element.get("hasForm", True)) or bool(_WRITE.search(text))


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
    return bool(value and re.search(r"(?<![\w.])" + re.escape(value) + r"(?![\w.])", snippet))


def page_key(url: str) -> tuple:
    return urlsplit(url)[:3]


_ERROR = re.compile(r"(?im)^\s*(?:[#>*-]+\s*)?(?:error\b|network error\b|server error\b|failed to\b)")
_VALIDATION = re.compile(r"(?im)^\s*(?:validation error|please complete|required fields?)\b")
def is_validation_error(text: str) -> bool:
    return bool(_VALIDATION.search(text))


EXPORT_STALL_SECONDS = 2.0
EXPORT_STALL_POLLS = 3


@dataclass
class Navigation:
    blocked: Blocked | None = None
    seen_pages: set[tuple[str, str, str]] = field(default_factory=set)
    listed: dict[int, tuple] = field(default_factory=dict)
    listed_url: str = ""
    submit_url: str | None = None
    baseline_url: str = ""
    baseline_rows: set[str] = field(default_factory=set)
    readback: set[str] = field(default_factory=set)
    submitted_values: set[str] = field(default_factory=set)
    needs_receipt: bool = False
    completed: tuple[tuple, str | int | None, frozenset[str]] | None = None
    submit_target: str | int | None = None
    handoff_unread: bool = False
    download_name: str | None = None
    eta: int | None = None
    unchanged_eta: int = 0
    export_sample: bool = True
    eta_since: float = 0.0
    filled: dict[str, str] = field(default_factory=dict)
    form_url: str = ""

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

    def begin_submit(self, url: str, baseline: object, target: str | int | None) -> None:
        # In-memory guard for one run. Restarts, other tabs and shell/Python writes are outside it.
        self.submit_url = url
        self.submit_target = target
        self.readback.clear()
        self.needs_receipt = True
        self.submitted_values = {normalized(v) for v in self.filled.values() if v.strip()}
        self.baseline_url = str(baseline.get("url", "")) if isinstance(baseline, dict) else ""
        rows = baseline.get("rows") if isinstance(baseline, dict) else None
        self.baseline_rows = {normalized(row) for row in rows[:20] if isinstance(row, str)} if isinstance(rows, list) else set()

    def receipt_page(self, landed: str) -> bool:
        return bool(self.submit_url and self.baseline_url
                    and page_key(landed) != page_key(self.submit_url)
                    and page_key(landed) == page_key(self.baseline_url))

    def observe_receipt(self, landed: str, text: str) -> None:
        if not self.receipt_page(landed):
            return
        if (_ERROR.search(text) or any(key.casefold() == "error" for key, _ in
                                      parse_qsl(urlsplit(landed).query, keep_blank_values=True))):
            return
        for line in text.splitlines()[:80]:
            if line.lstrip().startswith("#"):
                continue
            row = normalized(line.removeprefix("- ").strip())
            if 8 <= len(row) <= 500 and row not in self.baseline_rows and len(self.readback) < 20:
                self.readback.add(row)
        if self.submitted_values and any(
            all(includes(row, value) for value in self.submitted_values) for row in self.readback
        ):
            self.completed = (page_key(self.submit_url), self.submit_target, frozenset(self.submitted_values))
            self.submit_url = None
            self.filled.clear()

    def validation_error(self) -> None:
        self.submit_url = None

    def repeats_completed(self, url: str, target: str | int | None) -> bool:
        if self.completed is None:
            return False
        key, previous_target, values = self.completed
        current = frozenset(normalized(v) for v in self.filled.values() if v.strip())
        return page_key(url) == key and target == previous_target and (not current or current == values)

    def finish_problem(self, evidence: str, files: list[str] | None = None) -> Blocked | None:
        if self.blocked:
            return self.blocked
        if self.handoff_unread:
            return Blocked.HANDOFF_UNVERIFIED
        if self.needs_receipt:
            snippet = normalized(evidence.removeprefix("- ").strip())
            if not self.submitted_values or not 8 <= len(snippet) <= 500 or not any(
                snippet in row and all(includes(snippet, value) for value in self.submitted_values)
                for row in self.readback
            ):
                return Blocked.SUBMIT_UNVERIFIED
        if self.download_name is not None and not files:
            return Blocked.DOWNLOAD_MISSING
        return None


def message(reason: Blocked) -> str:
    return f"Blocked [{reason}]. {_MESSAGES[reason]}"

# The evaluate endpoint has a 4 KiB response cap. Only inspect named targets and
# never return a password, hidden value, or arbitrary document HTML.
def target_expression(selector: str | None, fields: list[str], *, expected_url: str, baseline: bool = False) -> str:
    import json

    return f"""(async () => {{
      if (location.href !== {json.dumps(expected_url)}) return null;
      const selector = {json.dumps(selector)};
      const fields = {json.dumps(fields[:8])};
      const query = (s) => {{ try {{ return document.querySelector(s); }} catch {{ return null; }} }};
      const el = selector === null ? document.activeElement : query(selector);
      const form = el?.form || el?.closest('form');
      const group = el?.closest('form, dialog, [role=dialog], [role=banner]');
      const describe = (el) => el ? {{
        tag: el.localName, role: el.getAttribute('role') || '',
        type: el.type || '', text: (el.innerText || el.getAttribute('aria-label') || el.value && el.type === 'submit' && el.value || '').slice(0, 120),
        href: (el.getAttribute('href') || '').slice(0, 200),
        placeholder: (el.getAttribute('placeholder') || '').slice(0, 80),
        download: el.getAttribute('download'),
        search: Boolean(form?.closest('[role=search]') || form?.querySelector('input[type=search]')),
        consent: /cookie|consent|privacy preferences/i.test(
          (group?.id || '') + ' ' + (group?.getAttribute('aria-label') || '')),
        hasForm: Boolean(form), invalid: Boolean(form?.querySelector(':invalid')),
      }} : null;
      const values = fields.map((key) => {{
        const field = query(key);
        if (!field || !('value' in field) || /^(password|hidden)$/i.test(field.type)) return null;
        return field.value.length <= 160 ? field.value : null;
      }});
      const result = {{href: location.href, target: describe(el), values}};
      if (!{json.dumps(baseline)}) return result;
      const link = Array.from(document.links).slice(0, 80).find((a) =>
        a.origin === location.origin && /^https?:$/.test(a.protocol) &&
        /^(?:saved records|(?:view )?(?:payment |order |record )?history|view records)$/i.test(a.textContent.trim()));
      if (!link) return result;
      try {{
        const response = await fetch(link.href, {{redirect: 'error', signal: AbortSignal.timeout(2500)}});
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
        const rows = Array.from(doc.querySelectorAll('li, tr, p'))
          .slice(0, 20).map((row) => row.textContent.trim().slice(0, 160));
        result.baseline = {{url: link.href, rows}};
      }} catch {{}}
      return result;
    }})()"""
