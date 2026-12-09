"""dom.room_style: a group's profile, its note line, Jev's state line and the over-share rule (synthetic text only)."""

from datetime import datetime, timedelta, timezone

import pytest

from dom import room_style
from dom.models import StoredMessage
from dom.room_style import RoomProfile, build_profile, hold_back, note_line, state_line
from dom.style import BASELINE, Line, Share
from dom.triage import Triage

T0 = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)


def human(text, minutes, sender=1, media=None):
    return Line("human", sender, text, T0 + timedelta(minutes=minutes), "-1", media)


def dom(text, minutes):
    return Line("dom", None, text, T0 + timedelta(minutes=minutes), "-1")


def lively_group():
    """Short lowercase messages with emoji, shorthand and particles, no full stops, over two weeks."""
    said = ["ngl that's funny 😂", "lol ok lah", "wait what 💀", "sure 😂", "idk tbh", "ya can lah", "omw", "haha ok 😂",
            "bruh", "eh ngl true"]
    lines = []
    for day in range(10):
        for n, text in enumerate(said):
            lines.append(human(text, -day * 24 * 60 - 60 + n * 2, sender=1 + n % 4))
    return sorted(lines, key=lambda line: line.at)


def plain_group():
    said = ["Are we still meeting on Friday at the usual place?", "Yes, I will be there around seven.",
            "Great, I will book the table for us.", "Thanks, see you then."]
    lines = []
    for day in range(6):
        for n, text in enumerate(said):
            lines.append(human(text, -day * 24 * 60 - 60 + n * 3, sender=1 + n % 2))
    return sorted(lines, key=lambda line: line.at)


# ---- the profile -----------------------------------------------------------------------------------------------------

def test_profile_of_a_lively_group():
    profile = build_profile(lively_group())
    assert profile is not None and profile.measured == 100
    assert profile.emoji_share == pytest.approx(0.4)
    assert profile.top_emoji[0] == "😂"
    assert profile.words[:2] == ("ngl", "lah")
    assert profile.full_stop == 0
    assert profile.usual_quarter is not None


def test_profile_needs_enough_messages_and_reads_at_most_300_human_messages():
    assert build_profile(lively_group()[:14]) is None
    many = [human(f"m {n}", -n, sender=1 + n % 3) for n in range(400)][::-1]
    assert build_profile(many).measured == room_style.PROFILE_HUMANS


def test_the_baseline_profile_says_only_what_the_old_line_said():
    line = note_line(RoomProfile.baseline(), None)
    assert line.startswith("this room: short messages")
    assert "emoji" not in line and "full stop" not in line


# ---- the note line ---------------------------------------------------------------------------------------------------

def test_note_line_for_an_unusual_group_describes_and_never_instructs():
    line = note_line(build_profile(lively_group()), "high")
    assert line.startswith("this room: short messages")
    assert "usually lowercase" in line
    assert "emoji in about 2 in 5 (😂 💀)" in line or "emoji in about 1 in 2 (😂 💀)" in line
    assert "says ngl and lah" in line
    assert "rarely ends with a full stop" in line
    assert line.endswith("lively right now.")
    for instruction in ("you should", "use ", "don't", "try ", "must"):
        assert instruction not in line.lower()


def test_note_line_for_a_plain_group_is_short():
    line = note_line(build_profile(plain_group()), "normal")
    assert "emoji" not in line and "says" not in line and "right now" not in line
    assert "usually capitalised" in line and "often ends with a full stop" in line
    assert len(line) < 160


def test_a_quiet_room_says_so():
    assert note_line(build_profile(lively_group()), "low").endswith("quiet right now.")


# ---- Jev's state line --------------------------------------------------------------------------------------------------

def test_state_line_counts_dom_people_and_energy():
    window = [human(f"m{n}", -30 + n, sender=1 + n % 4) for n in range(17)] + [dom("a", -12), dom("b", -11), dom("c", -10)]
    window.sort(key=lambda line: line.at)
    line = state_line(window, T0, usual_quarter=12.0)
    assert line == "Dom sent 3 of the last 20 messages here; about 4 people are talking; the room is winding down."
    assert "lively" in state_line(window, T0, usual_quarter=0.4)
    assert "room is" not in state_line(window, T0, usual_quarter=None)


def test_state_line_with_one_person_and_no_dom():
    line = state_line([human("hi", -1)], T0, usual_quarter=None)
    assert line == "Dom sent 0 of the last 1 messages here; 1 person is talking."


# ---- the over-share rule ---------------------------------------------------------------------------------------------

def verdict(action="reply", confidence=0.7, emoji="👍"):
    return Triage(action, emoji, None, confidence >= 0.35, confidence)


OVER = Share(dom=4, total=8, people=2)  # half the messages, a fair share is a third: 1.5x
WAY_OVER = Share(dom=5, total=8, people=2)
FAIR = Share(dom=2, total=8, people=2)


def test_over_his_share_a_reply_needs_085():
    assert hold_back(verdict("reply", 0.84), addressed=False, share=WAY_OVER) == "react"
    assert hold_back(verdict("reply", 0.84, emoji=None), addressed=False, share=WAY_OVER) == "skip"
    assert hold_back(verdict("reply", 0.85), addressed=False, share=WAY_OVER) is None
    assert hold_back(verdict("ignore", 0.2), addressed=False, share=WAY_OVER) == "react"  # an unsure verdict replies today


def test_the_rule_never_turns_a_confident_ignore_or_react_into_more():
    assert hold_back(verdict("ignore", 0.95), addressed=False, share=WAY_OVER) is None
    assert hold_back(verdict("react", 0.95), addressed=False, share=WAY_OVER) is None


def test_the_threshold_is_more_than_one_and_a_half_fair_shares():
    assert hold_back(verdict("reply", 0.5), addressed=False, share=OVER) is None
    assert hold_back(verdict("reply", 0.5), addressed=False, share=FAIR) is None


def test_addressed_always_answers():
    assert hold_back(verdict("reply", 0.1), addressed=True, share=Share(dom=9, total=10, people=1)) is None


def test_window_lines_from_stored_messages():
    rows = [
        StoredMessage(chat_id="-1", msg_id=1, text="hi", role="user", sender_user_id=5, visibility_scope="group",
                      created_at=(T0 - timedelta(minutes=3)).isoformat()),
        StoredMessage(chat_id="-1", msg_id=2, text="yo", role="assistant", is_bot=True, visibility_scope="group",
                      created_at=(T0 - timedelta(minutes=2)).isoformat()),
        StoredMessage(chat_id="-1", msg_id=3, text="beep", role="user", is_bot=True, sender_user_id=9,
                      visibility_scope="group", created_at=(T0 - timedelta(minutes=1)).isoformat()),
        StoredMessage(chat_id="-1", msg_id=None, text="/x", role="event", visibility_scope="group",
                      created_at=T0.isoformat()),
    ]
    lines = room_style.window_lines(rows)
    assert [line.who for line in lines] == ["human", "dom", "bot"]
    assert lines[0].sender == 5 and lines[0].at == T0 - timedelta(minutes=3)


async def test_profiles_are_cached_for_ten_minutes_and_fall_back():
    calls = []

    class FakeStore:
        async def group_style_lines(self, chat_id, since):
            calls.append(chat_id)
            return lively_group() if chat_id is None else lively_group()[:5]

    profiles = room_style.RoomProfiles()
    first = await profiles.get(FakeStore(), -1, T0)
    assert calls == [-1, None]  # too few here, so every group's
    assert first.measured == 100
    await profiles.get(FakeStore(), -1, T0 + timedelta(minutes=9))
    assert calls == [-1, None]
    await profiles.get(FakeStore(), -1, T0 + timedelta(minutes=11))
    assert calls == [-1, None, -1, None]

    assert first.usual_quarter is None  # every group's messages together say nothing about this room's pace

    class Busy:
        async def group_style_lines(self, chat_id, since):
            return lively_group()

    assert (await room_style.RoomProfiles().get(Busy(), -3, T0)).usual_quarter is not None  # its own pace

    class Empty:
        async def group_style_lines(self, chat_id, since):
            return []

    assert (await room_style.RoomProfiles().get(Empty(), -2, T0)).style == BASELINE


async def test_group_style_lines_read_groups_only_and_never_the_owners_private_scopes(tmp_path):
    from dom.store import Store

    store = Store(tmp_path, owner_id=111)
    try:
        at = (T0 - timedelta(hours=1)).isoformat()
        rows = [("-100", "group words", "group"), ("-100", "PRIVATE", "owner_private"), ("222", "DM words", "friend_dm"),
                ("-100", "[sticker]", "group")]
        for n, (chat, text, scope) in enumerate(rows, start=1):
            await store.record_new_message(StoredMessage(
                chat_id=chat, msg_id=n, text=text, role="user", sender_user_id=5, visibility_scope=scope, created_at=at,
                media_json='{"kind": "sticker"}' if text == "[sticker]" else None,
            ))
        since = (T0 - timedelta(days=14)).isoformat()
        group = await store.group_style_lines(-100, since)
        assert [(line.text, line.media) for line in group] == [("group words", None), ("", "sticker")]
        everywhere = await store.group_style_lines(None, since)
        assert {line.chat for line in everywhere} == {"-100"}
        assert "PRIVATE" not in {line.text for line in everywhere}
    finally:
        store.close()
