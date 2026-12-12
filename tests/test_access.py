"""`access.level`: the three values of an Ask first capability (K2 design §6.1, §7.2, §9.1)."""

from __future__ import annotations

import itertools

import pytest

from dom import access
from dom.config import AskFirstConfig, OpenersConfig, validate_config

SWITCH = {"openers_groups": "groups", "openers_friends": "friends"}


def config(tmp_path, *, switch: dict | None = None, ask_first: dict | None = None):
    raw = {"openers": switch or {}}
    if ask_first is not None:
        raw["ask_first"] = ask_first
    return validate_config(tmp_path, raw)


def test_ask_first_is_off_by_default():
    assert AskFirstConfig() == AskFirstConfig(enabled=False, openers_groups=False, openers_friends=False)


@pytest.mark.parametrize("capability", access.ASK_FIRST)
@pytest.mark.parametrize(("on", "named", "flag"), list(itertools.product((False, True), repeat=3)))
def test_the_full_matrix(tmp_path, capability, on, named, flag):
    result = access.level(
        config(tmp_path, switch={SWITCH[capability]: on}, ask_first={"enabled": flag, capability: named}), capability,
    )
    assert result == ("allow" if on else "ask" if named and flag else "off")


@pytest.mark.parametrize("capability", access.ASK_FIRST)
def test_flag_off_with_the_key_set_is_off(tmp_path, capability):
    assert access.level(config(tmp_path, ask_first={"enabled": False, capability: True}), capability) == "off"


def test_one_capability_set_to_ask_first_leaves_the_other_alone(tmp_path):
    loaded = config(tmp_path, switch={"friends": True}, ask_first={"enabled": True, "openers_groups": True})
    assert access.level(loaded, "openers_groups") == "ask"
    assert access.level(loaded, "openers_friends") == "allow"


def test_an_ask_first_switch_reads_as_off_to_code_that_reads_the_switch(tmp_path):
    """The encoding fails closed (§6.1): a reader that skips the gate, or a release without it, sees Off."""
    loaded = config(tmp_path, ask_first={"enabled": True, "openers_groups": True})
    assert loaded.openers.groups is False
    assert access.level(loaded, "openers_groups") == "ask"


def test_a_config_without_the_table_and_one_from_a_release_with_it_both_load(tmp_path):
    assert config(tmp_path).ask_first == AskFirstConfig()
    assert config(tmp_path, ask_first={"enabled": True, "openers_friends": True}).ask_first.openers_friends is True


def test_an_unknown_capability_is_refused(tmp_path):
    with pytest.raises(ValueError):
        access.level(config(tmp_path), "openers")  # the owner's DM has no Ask first


def test_openers_config_is_unchanged():
    assert OpenersConfig().groups is False and OpenersConfig().friends is False
