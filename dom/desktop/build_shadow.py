"""Attempt-local shadow evaluation for owner builds. No decisions or model calls.

Like the offline supervisor replay, look for short repeating paths. Here we
have real check transitions, but no fixture's ground truth or page snapshots.
Keep only opaque equality fingerprints and fixed check labels, and report the
first suspected detour with what happened later. No signal enters the prompt.
"""

from __future__ import annotations

import logging
from collections import Counter, deque
from contextlib import contextmanager
from hashlib import sha256
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dom.desktop.worker import Progress, Run

log = logging.getLogger(__name__)
WINDOW = 6


class BuildShadow:
    def __init__(self) -> None:
        self.window: deque[tuple[bytes, set[str]]] = deque(maxlen=WINDOW)
        self.passed: set[str] = set()
        self.signal = ""
        self.later_pass = 0

    def revised(self) -> None:
        # Prior advice and proof no longer concern this objective.
        self.window.clear()
        self.passed.clear()
        self.signal = ""
        self.later_pass = 0

    def measured_progress(self, step: int, checks: dict[str, tuple[int, bool]]) -> bool:
        passed = {name for name, (_, ok) in checks.items() if ok}
        progress = passed - self.passed
        self.passed = passed
        if progress:
            self.window.clear()
            if self.signal and not self.later_pass:
                self.later_pass = step
        return bool(progress)

    def observe(self, step: int, signature: tuple, checks: dict[str, tuple[int, bool]]) -> None:
        if self.measured_progress(step, checks) or self.signal:
            return

        # Ignore incidental pixel changes. Different pages, arguments or
        # returned text still distinguish two reads. Nothing raw survives.
        name, arguments, text, _screen = signature
        key = sha256(repr((name, arguments, text)).encode("utf-8", "replace")).digest()
        unconfirmed = {label for label, result in checks.items() if result == (step, False)}
        self.window.append((key, unconfirmed))
        if len(self.window) < WINDOW:
            return
        keys = [key for key, _ in self.window]
        for period in (1, 2, 3):
            if keys[period:] == keys[:-period]:
                self.signal = f"step={step} cycle={period}"
                return
        # A varying test tail (timing, file names, etc.) can hide a loop.
        counts = Counter(label for _, labels in self.window for label in labels)
        if any(count >= 3 for count in counts.values()):
            self.signal = f"step={step} repeated_unconfirmed"

    @contextmanager
    def reporting(self, run: Run, progress: Progress):
        try:
            yield
        finally:
            if self.signal and run.build is not None:
                # A successful finish returns directly from the tool loop.
                self.measured_progress(progress.steps, run.build.last_checks)
                log.info("Build %d shadow redirect %s later_pass=%s end_step=%d reported=%s",
                         run.task_id, self.signal, self.later_pass or "none", progress.steps, progress.outcome or "none")
