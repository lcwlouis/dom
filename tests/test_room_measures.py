"""dom.style's room measures for room style (Stage 2, R1): emoji, slang, punctuation, pace, energy and Dom's share.
Synthetic text only."""

from datetime import datetime, timedelta, timezone

import pytest

from dom import style
from dom.style import Line

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)


def human(text, minutes=0.0, sender=1, chat="-1", media=None):
    return Line("human", sender, text, T0 + timedelta(minutes=minutes), chat, media)


def dom(text, minutes=0.0, chat="-1", media=None):
    return Line("dom", None, text, T0 + timedelta(minutes=minutes), chat, media)


# ---- emoji ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, found", [
    ("haha 😂😂", ["😂", "😂"]),
    ("family 👨‍👩‍👧 here", ["👨‍👩‍👧"]),  # a ZWJ sequence is one emoji
    ("thumbs 👍🏽", ["👍🏽"]),  # a skin tone stays on its emoji
    ("go 🇸🇬!", ["🇸🇬"]),  # a flag is one emoji, not two letters
    ("love ❤️ it", ["❤️"]),
    ("press 1️⃣", ["1️⃣"]),
    ("rainbow 🏳️‍🌈", ["🏳️‍🌈"]),
    ("plain text, 100% (c) 2026 - ok", []),
    ("💀", ["💀"]),
    ("✓ done ★ rating ♪ la la 🄰", []),  # symbols that are text by default are not emoji
    ("✔️ ok ☀️", ["✔️", "☀️"]),  # unless they carry the emoji selector
    ("✅ ⭐ ⚽ ☕", ["✅", "⭐", "⚽", "☕"]),  # emoji by default
    ("❤️‍🔥", ["❤️‍🔥"]),
    ("🏴\U000E0067\U000E0062\U000E0073\U000E0063\U000E0074\U000E007F", ["🏴\U000E0067\U000E0062\U000E0073\U000E0063\U000E0074\U000E007F"]),
])
def test_emoji_finds_whole_clusters(text, found):
    assert style.emoji(text) == found


def test_emoji_only_and_the_measures_over_messages():
    texts = ["😂", "lol 😂", "ok", "👍🏽 👍🏽", "nice 💀", "sure"]
    assert style.emoji_only("😂 💀") and style.emoji_only("👨‍👩‍👧") and not style.emoji_only("lol 😂")
    assert not style.emoji_only("") and not style.emoji_only("   ")
    assert style.emoji_share(texts) == pytest.approx(4 / 6)
    assert style.emoji_only_share(texts) == pytest.approx(2 / 6)
    assert style.top_emoji(texts) == ["😂", "👍🏽", "💀"]  # by count, ties by first seen
    assert style.top_emoji([]) == [] and style.emoji_share([]) is None


# ---- slang --------------------------------------------------------------------------------------------------------

def test_slang_counts_whole_words_by_family():
    texts = ["ngl that was good", "idk tbh", "u coming?", "bro what", "wah sia", "nothing here", "Bromance unrelated"]
    shares = style.slang(texts)
    assert set(shares) == set(style.SLANG)
    assert shares["shorthand"] == pytest.approx(2 / 7)
    assert shares["spelling"] == pytest.approx(1 / 7)
    assert shares["address"] == pytest.approx(1 / 7)  # "Bromance" is not "bro"
    assert shares["singlish"] == pytest.approx(1 / 7)
    assert style.slang([]) == {}


def test_slang_ignores_words_inside_other_words():
    assert style.slang(["you're unready", "pleasure", "furthermore"]) == dict.fromkeys(style.SLANG, 0.0)


# ---- punctuation and length -----------------------------------------------------------------------------------------

def test_punctuation_shares():
    texts = ["Sure.", "ok...", "what?", "wow!!", "fine", "hmm…", "Done.  "]
    p = style.punctuation(texts)
    assert p["full_stop"] == pytest.approx(2 / 7)  # an ellipsis is not a full stop
    assert p["question"] == pytest.approx(1 / 7)
    assert p["double_bang"] == pytest.approx(1 / 7)
    assert p["ellipsis"] == pytest.approx(2 / 7)
    assert style.punctuation([]) == {}


def test_length_p90():
    assert style.length_p90(["a" * n for n in range(1, 11)]) == 9
    assert style.length_p90([" hi "]) == 2
    assert style.length_p90([]) is None


# ---- media -----------------------------------------------------------------------------------------------------------

def test_sticker_and_gif_shares_count_every_human_message():
    lines = [human("hi"), human("", 1, media="sticker"), human("", 2, media="animation"), human("cap", 3, media="photo"),
             dom("", 4, media="sticker")]
    shares = style.media_shares(lines)
    assert shares == {"sticker": pytest.approx(1 / 4), "gif": pytest.approx(1 / 4)}
    assert style.media_shares([dom("x")]) == {}


# ---- pace ------------------------------------------------------------------------------------------------------------

def test_pace_messages_per_active_hour_burst_gap_and_quick_share():
    lines = [
        human("a", 0, 1), human("b", 0.5, 1), human("c", 1, 1),  # one burst, 30 s apart
        human("d", 20, 2),  # 19 minutes later: not quick
        human("e", 20.5, 3),  # within a minute of the one before, from someone else
        human("f", 125, 1),  # two hours on: a second active hour
    ]
    pace = style.pace(lines)
    assert pace["per_active_hour"] == pytest.approx(6 / 2)
    assert pace["burst_gap"] == pytest.approx(30)  # seconds, inside a turn
    assert pace["quick_share"] == pytest.approx(3 / 5)  # of the messages with one before them
    assert style.pace([]) == {"per_active_hour": None, "burst_gap": None, "quick_share": None}


# ---- energy ----------------------------------------------------------------------------------------------------------

def _history(per_bucket):
    """Human messages in 15-minute buckets on earlier days, `per_bucket` messages each, ten active buckets."""
    lines = []
    for b in range(10):
        for m in range(per_bucket):
            lines.append(human(f"m{b}{m}", -24 * 60 - 15 * b + m * 0.1, sender=1 + m % 3))
    return sorted(lines, key=lambda line: line.at)


@pytest.mark.parametrize("recent, label", [(0, "low"), (1, "low"), (4, "normal"), (9, "high")])
def test_energy_against_the_groups_usual_quarter_hour(recent, label):
    lines = _history(4) + [human(f"r{n}", -10 + n * 0.5, sender=1 + n % 2) for n in range(recent)]
    ratio = style.energy_ratio(lines, T0)
    assert ratio == pytest.approx(recent / 4)
    assert style.energy_label(ratio) == label


def test_energy_needs_some_history():
    assert style.energy_ratio([human("a", -5)], T0) is None
    assert style.energy_label(None) is None


# ---- Dom's share and reach -------------------------------------------------------------------------------------------

def test_dom_share_with_dom_absent():
    share = style.dom_share([human("a", -30, 1), human("b", -20, 2)], since=T0 - timedelta(hours=1))
    assert share.dom == 0 and share.total == 2 and share.people == 2
    assert share.fraction == 0 and share.fair == pytest.approx(1 / 3) and not share.over(1.5)


def test_dom_share_of_the_last_hour_and_of_the_last_n():
    lines = [human("old", -120, 1), dom("old", -119)]
    lines += [human("a", -50, 1), dom("x", -49), human("b", -40, 2), dom("y", -39), dom("z", -38), human("c", -30, 1)]
    hour = style.dom_share(lines, since=T0 - timedelta(hours=1))
    assert (hour.dom, hour.total, hour.people) == (3, 6, 2)
    assert hour.fraction == pytest.approx(0.5) and hour.fair == pytest.approx(1 / 3)
    assert hour.over(1.4) and not hour.over(1.5)  # 0.5 is exactly 1.5 x a third: "more than" is strict
    last = style.dom_share(lines, last=4)
    assert (last.dom, last.total) == (2, 4)


def test_dom_share_leaves_other_bots_out():
    lines = [human("a", -5, 1), Line("bot", 9, "beep", T0 - timedelta(minutes=4), "-1"), dom("x", -3)]
    share = style.dom_share(lines, since=T0 - timedelta(hours=1))
    assert (share.dom, share.total, share.people) == (1, 2, 1)


def test_dom_reach_is_the_share_of_his_turns_someone_answered_within_ten_minutes():
    lines = [
        dom("one", 0), dom("one more", 0.1), human("reply", 3),  # reached
        dom("two", 10), human("much later", 30),  # not reached: 20 minutes
        dom("three", 40), human("x", 52),  # not reached: twelve minutes
    ]
    assert style.dom_reach(lines) == pytest.approx(1 / 3)
    assert style.dom_reach([human("a")]) is None


# ---- tells carries the new rows ----------------------------------------------------------------------------------------

def test_tells_reports_the_new_measures_for_dom_and_the_room():
    lines = []
    for n in range(20):
        lines.append(human("ngl that's funny 😂" if n % 2 else "Sure.", n * 3, sender=1 + n % 3))
        lines.append(dom("haha ok", n * 3 + 1))
    lines.append(human("", 61, media="sticker"))
    scores = style.tells(lines, now=T0 + timedelta(minutes=62))
    assert scores["room_emoji_share"] == pytest.approx(0.5) and scores["dom_emoji_share"] == 0
    assert scores["room_full_stop"] == pytest.approx(0.5)
    assert scores["room_slang_shorthand"] == pytest.approx(0.5) and scores["dom_slang_shorthand"] == 0
    assert scores["room_sticker_share"] == pytest.approx(1 / 21)
    assert scores["dom_share_last_50"] == pytest.approx(20 / 41, abs=0.02)
    assert scores["dom_share_hour"] is not None and scores["fair_share_hour"] == pytest.approx(1 / 4)
    assert scores["dom_reach"] == 1  # the sticker answers his last one
    assert "room_messages_per_active_hour" in scores and "room_energy_ratio" in scores
    # The media label row is not a typed message: the old measures see the same messages as before.
    assert scores["room_messages"] == 20
    assert all(isinstance(v, (int, float)) or v is None for v in scores.values())  # numbers only


def test_tag_characters_cannot_smuggle_text_into_an_emoji():
    hidden = "".join(chr(0xE0000 + ord(c)) for c in "secret name here")
    found = style.emoji("🏴" + hidden)
    assert found == ["🏴"]  # a subdivision flag is at most six tags and a cancel tag


@pytest.mark.parametrize("text", ["U-turn ahead", "a U.S. trip", "BC era", "wanna-be", "Sia concert", "the UR code"])
def test_slang_false_friends_are_not_slang(text):
    assert not any(style.slang([text]).values())


@pytest.mark.parametrize("text, family", [("Ngl it's fine", "shorthand"), ("u ok?", "spelling"), ("BRO", "address"),
                                          ("wah sia", "singlish"), ("ok bc tired", "spelling")])
def test_slang_still_counts_the_real_thing(text, family):
    assert style.slang([text])[family] == 1


def test_energy_is_normal_for_the_rooms_usual_burst_even_across_a_quarter_hour_mark():
    """The review's case: identical bursts of ten messages that straddle a quarter-hour mark every hour."""
    lines = []
    for hour in range(8):
        start = T0 + timedelta(hours=hour, minutes=13)
        lines += [Line("human", 1 + n % 3, "x", start + timedelta(seconds=22 * n), "-1") for n in range(10)]
    now = lines[-1].at + timedelta(seconds=10)
    assert style.energy_label(style.energy_ratio(lines, now)) == "normal"
    assert style.usual_quarter(lines, now) == 10


def test_dom_reach_leaves_out_turns_too_recent_to_judge():
    lines = [dom("one", 0), human("reply", 3), dom("two", 10), human("much later", 30), dom("three", 31)]
    assert style.dom_reach(lines) == pytest.approx(1 / 2)  # "three" is a minute before the data ends
