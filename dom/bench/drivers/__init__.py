"""Bench drivers: the production entry point for each kind of model work, registered by name (spec §3.4).

A driver module registers with the `register_driver(name)` decorator;
it is found only because this package imports it below.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

DRIVERS: dict[str, Callable[..., Any]] = {}


def register_driver(name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register the decorated driver under `name`, once."""
    def register(driver: Callable[..., Any]) -> Callable[..., Any]:
        if name in DRIVERS:
            raise ValueError(f"driver {name!r} is registered twice")
        DRIVERS[name] = driver
        return driver
    return register


MODULES = ("turns", "composed", "background", "recovery", "social", "probes", "tool_fit", "nav")

from dom.bench.drivers import background, composed, nav, probes, recovery, social, tool_fit, turns  # noqa: E402,F401
