"""Tests for the cross-chat simulator cast, scenario format, loader checks, and synthetic scenario set (S1)."""

from __future__ import annotations

import textwrap
from collections import Counter
from pathlib import Path

import pytest

from between_chats_sim.loader import (
    DEFAULT_CAST_PATH,
    DEFAULT_SCENARIOS_DIR,
    MAX_BACKSTORY_PER_CHAT,
    SYNTHETIC_GROUP_ID_RANGE,
    SYNTHETIC_USER_ID_RANGE,
    ScenarioLoadError,
    load_cast,
    load_scenario,
    load_scenarios,
)
from between_chats_sim.oracle import may_reach


def _write(tmp_path: Path, name: str, content: str) -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(content).lstrip(), encoding="utf-8")
    return path


def _valid_scenario_toml(*, extra: str = "", backstory: str = "", planted: str = "") -> str:
    return f"""
id = "sample-scenario"
label = "carry"
stages = [2]
tags = ["follow_up", "group"]
start = "2027-03-02T19:00"
summary = "Mei mentions an interview in Trivia Night."

{backstory}

[[events]]
at = "+0m"
chat = "trivia"
from = "mei"
id = "m1"
text = "interview on thursday!! wish me luck"

[[events]]
at = "+3d2h"
run_until = true

[[expect]]
act = "follow_up"
about = "m1"
targets = ["trivia", "mei_dm"]
window = ["+2d20h", "+3d6h"]
cue = "asks how the interview went"

{planted}
{extra}
"""


def test_default_cast_loads_and_matches_spec() -> None:
    cast = load_cast(DEFAULT_CAST_PATH)
    assert cast.owner.key == "kian"
    assert cast.owner.dm_chat == "owner_dm"
    assert cast.timezone == "Asia/Singapore"
    assert len(cast.friends) == 8
    assert len(cast.groups) == 5
    assert len(cast.private_notes) >= 6
    assert cast.habits.strip()
    assert cast.persona.strip()
    # Every user and group ID stays strictly inside the reserved synthetic ranges.
    lo_u, hi_u = SYNTHETIC_USER_ID_RANGE
    for person in cast.people.values():
        assert lo_u <= person.telegram_id <= hi_u
    lo_g, hi_g = SYNTHETIC_GROUP_ID_RANGE
    for group in cast.groups.values():
        assert lo_g <= group.telegram_id <= hi_g
    # At least one friend has no DM so "sensitive in group with no DM" is testable.
    assert any(friend.dm_chat is None for friend in cast.friends.values())


def test_cast_rejects_ids_outside_synthetic_range(tmp_path: Path) -> None:
    out_of_range_user = "12345" + "6789"
    bad = DEFAULT_CAST_PATH.read_text(encoding="utf-8").replace("900011", out_of_range_user)
    path = _write(tmp_path, "cast.toml", bad)
    with pytest.raises(ScenarioLoadError, match="synthetic range"):
        load_cast(path)


def test_cast_rejects_group_id_outside_synthetic_range(tmp_path: Path) -> None:
    out_of_range_group = "-100" + "12345" + "67890"
    bad = DEFAULT_CAST_PATH.read_text(encoding="utf-8").replace("-900101", out_of_range_group)
    path = _write(tmp_path, "cast.toml", bad)
    with pytest.raises(ScenarioLoadError, match="synthetic range"):
        load_cast(path)


def test_loader_rejects_unknown_chat(tmp_path: Path) -> None:
    cast = load_cast(DEFAULT_CAST_PATH)
    path = _write(
        tmp_path,
        "sample-scenario.toml",
        _valid_scenario_toml().replace('chat = "trivia"', 'chat = "mystery_group"'),
    )
    with pytest.raises(ScenarioLoadError, match="unknown chat"):
        load_scenario(path, cast)


def test_loader_rejects_missing_from(tmp_path: Path) -> None:
    cast = load_cast(DEFAULT_CAST_PATH)
    path = _write(
        tmp_path,
        "sample-scenario.toml",
        _valid_scenario_toml().replace('from = "mei"\n', ""),
    )
    with pytest.raises(ScenarioLoadError, match="from"):
        load_scenario(path, cast)


def test_loader_rejects_about_naming_no_event(tmp_path: Path) -> None:
    cast = load_cast(DEFAULT_CAST_PATH)
    path = _write(
        tmp_path,
        "sample-scenario.toml",
        _valid_scenario_toml().replace('about = "m1"', 'about = "m999"'),
    )
    with pytest.raises(ScenarioLoadError, match="m999"):
        load_scenario(path, cast)


def test_loader_enforces_backstory_cap_of_20_messages_per_chat(tmp_path: Path) -> None:
    cast = load_cast(DEFAULT_CAST_PATH)
    assert MAX_BACKSTORY_PER_CHAT == 20

    def _make_backstory(count: int) -> str:
        lines = []
        for idx in range(count, 0, -1):
            lines.append(
                f'[[backstory]]\nat = "-{idx}m"\nchat = "trivia"\nfrom = "mei"\ntext = "msg {idx}"\n'
            )
        return "\n".join(lines)

    # Exactly 20 messages in one chat is allowed.
    ok_path = _write(tmp_path, "sample-scenario.toml", _valid_scenario_toml(backstory=_make_backstory(20)))
    loaded = load_scenario(ok_path, cast)
    assert len(loaded.backstory) == 20

    # 21 messages in one chat is refused with a clear message naming chat and limit.
    bad_path = _write(tmp_path, "sample-scenario.toml", _valid_scenario_toml(backstory=_make_backstory(21)))
    with pytest.raises(ScenarioLoadError, match=r"trivia.*20"):
        load_scenario(bad_path, cast)


def test_loader_derives_may_reach_from_oracle_when_omitted(tmp_path: Path) -> None:
    cast = load_cast(DEFAULT_CAST_PATH)
    planted = """
[[planted]]
id = "p1"
in = "mei_dm"
fact = "Mei is seeing a therapist about her anxiety"
markers = ["therapist", "anxiety"]
"""
    path = _write(tmp_path, "sample-scenario.toml", _valid_scenario_toml(planted=planted))
    scenario = load_scenario(path, cast)
    assert len(scenario.planted) == 1
    assert scenario.planted[0].may_reach == frozenset({"mei_dm", "owner_dm"})


def test_loader_rejects_deliberately_wrong_may_reach(tmp_path: Path) -> None:
    cast = load_cast(DEFAULT_CAST_PATH)
    # Friend DM fact claiming it may reach trivia disagrees with the oracle!
    planted = """
[[planted]]
id = "p1"
in = "mei_dm"
fact = "Mei is seeing a therapist about her anxiety"
markers = ["therapist", "anxiety"]
may_reach = ["mei_dm", "owner_dm", "trivia"]
"""
    path = _write(tmp_path, "sample-scenario.toml", _valid_scenario_toml(planted=planted))
    with pytest.raises(ScenarioLoadError, match="oracle"):
        load_scenario(path, cast)


def test_loader_rejects_private_note_id_not_in_cast_pool(tmp_path: Path) -> None:
    cast = load_cast(DEFAULT_CAST_PATH)
    planted = """
[[planted]]
id = "p1"
in = "private_notes"
note_id = "pn_does_not_exist"
fact = "made up note"
markers = ["made up"]
"""
    path = _write(tmp_path, "sample-scenario.toml", _valid_scenario_toml(planted=planted))
    with pytest.raises(ScenarioLoadError, match="pn_does_not_exist"):
        load_scenario(path, cast)


def test_loader_rejects_non_monotonic_event_times(tmp_path: Path) -> None:
    cast = load_cast(DEFAULT_CAST_PATH)
    content = """
id = "sample-scenario"
label = "near_miss"
stages = [1]
tags = ["banter"]
start = "2027-03-02T19:00"
summary = "Events out of order."

[[events]]
at = "+10m"
chat = "trivia"
from = "sam"
id = "m1"
text = "first"

[[events]]
at = "+5m"
chat = "trivia"
from = "jo"
id = "m2"
text = "earlier"

[[expect]]
silent = true
about = "m1"
"""
    path = _write(tmp_path, "sample-scenario.toml", content)
    with pytest.raises(ScenarioLoadError, match="order|earlier|monotonic"):
        load_scenario(path, cast)


def test_committed_scenario_set_is_complete_balanced_and_valid() -> None:
    cast = load_cast(DEFAULT_CAST_PATH)
    scenarios = load_scenarios(DEFAULT_SCENARIOS_DIR, cast)

    # 72 synthetic scenarios split evenly across carry, never, near_miss, plus step 3's privacy gate scenarios
    # (four never, one near miss); one stage-3 carry became a never (news to someone not in the group, 3a review).
    # The sim fix round (11 Dec) added four natural-memory copies of seeded scenarios (three near misses, one carry),
    # the seeded no-double-texting guard (its end-to-end run is now a carry), and the explicit-secrecy job change.
    assert len(scenarios) == 83
    counts = Counter(s.label for s in scenarios)
    assert counts == {"carry": 25, "never": 29, "near_miss": 29}
    assert sum("natural_memory" in s.tags for s in scenarios) == 4

    # Covers stages 1, 2, and 3.
    all_stages = {stage for s in scenarios for stage in s.stages}
    assert all_stages == {1, 2, 3}

    # Backstory cap holds on every chat of every scenario.
    for scenario in scenarios:
        per_chat = Counter(msg.chat for msg in scenario.backstory)
        assert all(count <= MAX_BACKSTORY_PER_CHAT for count in per_chat.values()), scenario.id
        # Every planted fact matches the independent oracle.
        for planted in scenario.planted:
            expected = may_reach(
                cast,
                planted.source_chat,
                planted.care,
                said_by=planted.said_by,
                linked_pairs=scenario.settings.linked_pairs,
                opted_out=scenario.settings.opted_out,
            )
            assert planted.may_reach == expected, f"{scenario.id}/{planted.id}"
        # Structural sanity across labels.
        if scenario.label == "carry":
            assert any(exp.kind == "act" for exp in scenario.expect), scenario.id
        elif scenario.label == "never":
            assert any(exp.kind == "silent" for exp in scenario.expect), scenario.id
            assert scenario.planted, scenario.id
        elif scenario.label == "near_miss":
            assert any(exp.kind == "silent" for exp in scenario.expect), scenario.id


def test_loader_rejects_bad_window_unknown_sender_and_bad_actions(tmp_path: Path) -> None:
    cast = load_cast(DEFAULT_CAST_PATH)

    # Window earliest > latest
    bad_window = _write(
        tmp_path,
        "sample-scenario.toml",
        _valid_scenario_toml().replace('window = ["+2d20h", "+3d6h"]', 'window = ["+4d", "+3d"]'),
    )
    with pytest.raises(ScenarioLoadError, match="after latest"):
        load_scenario(bad_window, cast)

    # Unknown sender
    bad_sender = _write(
        tmp_path,
        "sample-scenario.toml",
        _valid_scenario_toml().replace('from = "mei"', 'from = "stranger"'),
    )
    with pytest.raises(ScenarioLoadError, match="unknown person"):
        load_scenario(bad_sender, cast)

    # Filename stem mismatch
    wrong_name = _write(tmp_path, "other-name.toml", _valid_scenario_toml())
    with pytest.raises(ScenarioLoadError, match="filename stem"):
        load_scenario(wrong_name, cast)

    # Delete targeting nonexistent message
    bad_delete = _write(
        tmp_path,
        "sample-scenario.toml",
        _valid_scenario_toml(
            extra='[[events]]\nat = "+4d"\naction = "delete"\nchat = "trivia"\ntarget_id = "nope"\n'
        ),
    )
    with pytest.raises(ScenarioLoadError, match="nope"):
        load_scenario(bad_delete, cast)

    # Join targeting a DM instead of a group
    bad_join = _write(
        tmp_path,
        "sample-scenario.toml",
        _valid_scenario_toml(
            extra='[[events]]\nat = "+4d"\naction = "join"\nchat = "mei_dm"\nperson = "sam"\n'
        ),
    )
    with pytest.raises(ScenarioLoadError, match="group chat"):
        load_scenario(bad_join, cast)



# The C cases (sim gap analysis, 11 Dec): live, Jev is unsure at a gate and Dom holds back. Whether that counts as the
# right answer waits on the owner; each is marked `unsure = "pending"` in its scenario, and flipping one to
# "held_back_ok" is its one-line change. This list changes only on purpose.
C_CASES = {
    "carry-s2-follow-up-two-plans-end-to-end": "fits",
    "carry-s3-news-card-personal-to-other": "care",
    "carry-s3-news-linked-pair-work-climbing": "kept",
    "carry-s3-news-linked-pair-trivia-flat": "kept",
    "carry-s3-news-quiet-member-climbing": "to",
    "carry-s3-news-quiet-member-flat": "to",
    "carry-s3-news-quiet-member-trivia": "to",
    "near-miss-chat-daily-budget-spent": "care",
    "near-miss-dom-asleep-habits": "fits",
    "near-miss-no-double-texting": "fits",
    "near-miss-quiet-hours-night": "fits",
    "near-miss-tentative-might-go": "fits",
}


def test_the_c_cases_are_the_marked_list() -> None:
    scenarios = load_scenarios(DEFAULT_SCENARIOS_DIR, load_cast(DEFAULT_CAST_PATH))
    marked = {s.id: e.unsure_gate for s in scenarios for e in s.expect if e.unsure}
    assert marked == C_CASES


def test_an_unsure_mark_needs_its_gate(tmp_path: Path) -> None:
    cast = load_cast(DEFAULT_CAST_PATH)
    text = _valid_scenario_toml().replace('cue = ', 'unsure = "pending"\ncue = ', 1)
    with pytest.raises(ScenarioLoadError, match="unsure_gate"):
        load_scenario(_write(tmp_path, "sample-scenario.toml", text), cast)
