"""The level of a config-backed capability that may be Ask first: Off, Ask first or Allow (K2, design §6.1).

A capability set to Ask first keeps its own switch off and is named in `[ask_first]` (§7.2). This module is the only
reader of `config.ask_first`, and the only place outside dom/config.py and the Settings API that reads the opener
switches for groups and friends (tests/test_access_call_sites.py holds both). Code that reads a switch directly sees
Off for an Ask first capability, never Allow. Pure and free of I/O, so a hot loop may call it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, get_args

if TYPE_CHECKING:
    from dom.config import Config

Level = Literal["off", "ask", "allow"]
AskFirst = Literal["openers_groups", "openers_friends"]
ASK_FIRST: tuple[AskFirst, ...] = get_args(AskFirst)


def _switch(config: Config, capability: AskFirst) -> bool:
    if capability == "openers_groups":
        return config.openers.groups
    if capability == "openers_friends":
        return config.openers.friends
    raise ValueError(f"unknown capability {capability!r}")


def level(config: Config, capability: AskFirst) -> Level:
    """Allow when the switch is on. Ask when it is off, the flag is on and `[ask_first]` names it. Off otherwise."""
    if _switch(config, capability):
        return "allow"
    if config.ask_first.enabled and getattr(config.ask_first, capability):
        return "ask"
    return "off"
