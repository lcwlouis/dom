"""Attempt-local shadow evaluation for owner builds. No decisions or model calls.

Like the offline supervisor replay, look for short repeating paths. Here we
have real check transitions, but no fixture's ground truth or page snapshots.
Keep only opaque equality fingerprints and fixed check labels, and report the
first suspected detour between passes. No signal enters the prompt.
"""

from __future__ import annotations

import logging
from collections import Counter, deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dom.desktop.worker import Progress, Run

log = logging.getLogger(__name__)
WINDOW = 6
MAX_PERIOD = 7


@dataclass
class _Alert:
    kind: str
    step: int
    later_pass: int | None = None

    @property
    def signal(self) -> str:
        return f"step={self.step} {self.kind}"


@dataclass
class _Episode:
    short: _Alert | None
    long: _Alert | None


def _pattern(window: list[tuple[bytes, set[str]]]) -> str:
    """A six-action suspicion. Varying output can hide a repeated failed check."""
    keys = [key for key, _ in window]
    for period in (1, 2, 3):
        if keys[period:] == keys[:-period]:
            return f"cycle={period}"
    counts = Counter(label for _, labels in window for label in labels)
    return "repeated_unconfirmed" if any(count >= 3 for count in counts.values()) else ""


class BuildShadow:
    def __init__(self) -> None:
        self.window: deque[tuple[bytes, set[str]]] = deque(maxlen=3 * MAX_PERIOD)
        self.passed: set[str] = set()
        self.short: _Alert | None = None
        self.long: _Alert | None = None
        self.cleared: list[_Episode] = []
        self.revisions = self.retired_short = self.retired_long = 0

    @property
    def signal(self) -> str:
        return self.short.signal if self.short else ""

    def _episodes(self) -> list[_Episode]:
        if self.short or self.long:
            return [*self.cleared, _Episode(self.short, self.long)]
        return self.cleared

    def evidence(self) -> dict:
        """Only final-objective alerts can be compared with the receipt. A later draft pass
        is not verification. The independently assigned receipt outcome remains authoritative."""
        # Keep the latest pair in the original receipt fields even after a pass.
        episodes = self._episodes()
        latest = episodes[-1] if episodes else _Episode(None, None)
        return {
            "revisions": self.revisions, "retired_short": self.retired_short, "retired_long": self.retired_long,
            "earlier": [asdict(episode) for episode in episodes[:-1]],
            "sustained": self.long is not None,
            **asdict(latest),
        }

    def revised(self) -> None:
        self.revisions += 1
        self.retire()

    def retire(self) -> None:
        """Neither a new brief nor a new fix attempt inherits a warning."""
        for episode in self._episodes():
            self.retired_short += int(episode.short is not None)
            self.retired_long += int(episode.long is not None)
        self.cleared.clear()
        self.window.clear()
        self.passed.clear()
        self.short = self.long = None

    def measured_progress(self, step: int, checks: dict[str, tuple[int, bool]]) -> bool:
        passed = {name for name, (_, ok) in checks.items() if ok}
        progress = passed - self.passed
        self.passed = passed
        if progress:
            self.window.clear()
            for alert in (self.short, self.long):
                if alert:
                    alert.later_pass = step
            if self.short or self.long:
                self.cleared.append(_Episode(self.short, self.long))
                self.short = self.long = None
        return bool(progress)

    def observe(self, step: int, signature: tuple, checks: dict[str, tuple[int, bool]]) -> None:
        if self.measured_progress(step, checks) or (self.short and self.long):
            return

        # Ignore incidental pixel changes. Different pages, arguments or
        # returned text still distinguish two reads. Nothing raw survives.
        name, arguments, text, _screen = signature
        key = sha256(repr((name, arguments, text)).encode("utf-8", "replace")).digest()
        unconfirmed = {label for label, result in checks.items() if result == (step, False)}
        self.window.append((key, unconfirmed))
        if len(self.window) < WINDOW:
            return
        window = list(self.window)
        kind = _pattern(window[-WINDOW:])
        if kind and not self.short:
            self.short = _Alert(kind, step)

        # Two different paths of the same length are not one loop. Require an
        # exact repeating path over at least twelve steps and three full cycles.
        if not self.long and len(window) >= 2 * WINDOW:
            keys = [key for key, _ in window]
            for period in range(1, MAX_PERIOD + 1):
                size = max(2 * WINDOW, 3 * period)
                if len(keys) >= size and keys[-size + period:] == keys[-size:-period]:
                    self.long = _Alert(f"cycle={period}", step)
                    break
            else:
                if kind == "repeated_unconfirmed" and _pattern(window[-2 * WINDOW:-WINDOW]) == kind:
                    first = Counter(label for _, labels in window[-2 * WINDOW:-WINDOW] for label in labels)
                    last = Counter(label for _, labels in window[-WINDOW:] for label in labels)
                    if any(first[label] >= 3 and last[label] >= 3 for label in first):
                        self.long = _Alert(kind, step)

    @contextmanager
    def reporting(self, run: Run, progress: Progress):
        try:
            yield
        finally:
            if (self.short or self.long or self.cleared) and run.build is not None:
                # A successful finish returns directly from the tool loop.
                self.measured_progress(progress.steps, run.build.last_checks)
                for episode in self._episodes():
                    if short := episode.short:
                        log.info("Build %d shadow redirect %s later_pass=%s end_step=%d reported=%s",
                                 run.task_id, short.signal, short.later_pass or "none", progress.steps,
                                 progress.outcome or "none")
