"""Bench checks: pure functions over a sample's outcome, provenance and calls, registered by kind (spec §3.5).

A check module registers with the `register_check(kind)` decorator;
it is found only because this package imports it below.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

CHECKS: dict[str, Callable[..., Any]] = {}


def register_check(kind: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register the decorated check under `kind`, once."""
    def register(check: Callable[..., Any]) -> Callable[..., Any]:
        if kind in CHECKS:
            raise ValueError(f"check kind {kind!r} is registered twice")
        CHECKS[kind] = check
        return check
    return register


MODULES = ("core", "turns", "tools", "background", "compat", "global_")

from dom.bench.checks import background, compat, core, global_, tools, turns  # noqa: E402,F401
