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


def levels(config: Config, capability: AskFirst) -> list[Level]:
    """The levels Settings offers: Ask first only while the rollout flag is on."""
    return ["off", "ask", "allow"] if config.ask_first.enabled else ["off", "allow"]


def encoding(capability: AskFirst, level: Level) -> dict[tuple[str, ...], bool | None]:
    """The config.toml values a level is saved as (K2 design §7.2), all in one write. Only Ask first names the
    capability in `[ask_first]`; Off and Allow remove that key (None), so no Ask first is left hidden."""
    switch = ("openers", "groups" if capability == "openers_groups" else "friends")
    return {switch: level == "allow", ("ask_first", capability): True if level == "ask" else None}


def named(config: Config) -> tuple[AskFirst, ...]:
    """The capabilities `[ask_first]` names, whether or not the flag is on."""
    return tuple(capability for capability in ASK_FIRST if getattr(config.ask_first, capability))


def without_asks(config: Config) -> Config:
    """`config` with nothing named in `[ask_first]`: each capability it named reads what its own switch says, Off, or
    Allow when the switch was turned on meanwhile (an older release, which can't see Ask first, only has the switch)."""
    return config.model_copy(update={"ask_first": config.ask_first.model_copy(update=dict.fromkeys(ASK_FIRST, False))})
