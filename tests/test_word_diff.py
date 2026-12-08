"""A small note edit shows once with its changed words marked; a rewrite keeps both lines. All note text is made up."""

from __future__ import annotations

import pytest

from dom.memory_edit import format_summary, memory_diff
from dom.memory_pass import _Applied, _edits
from dom.proposals import soul_edit_lines
from dom.web.shared import _proposals
from dom.word_diff import inline_rows, marked, marked_within, word_runs
from test_memory_edit import _ctx, _enable_self_edit
from test_traits import put
from tghelpers import OWNER

NOTE = "private/USER.md"


def _card(old: str, new: str) -> list[str]:
    """The Telegram card's lines under its heading and the diff's headers."""
    body = {"file": NOTE, "old": old, "new": new}
    lines = format_summary("#p1 Tidy", body).split("\n")
    assert lines[:4] == ["#p1 Tidy", "", f"--- a/{NOTE}", f"+++ b/{NOTE}"] and lines[4].startswith("@@")
    return lines[5:]


@pytest.mark.parametrize(("old", "new", "shown"), [
    ("- Drinks coffee every morning", "- Drinks matcha every morning", "~- Drinks [-coffee-]{+matcha+} every morning"),
    ("- Likes tea, mostly green", "- Likes tea; mostly green", "~- Likes tea[-,-]{+;+} mostly green"),
    ("- Walks on Sundays", "- Walks on most Sundays", "~- Walks on {+most +}Sundays"),
    ("- Walks on most Sundays", "- Walks on Sundays", "~- Walks on [-most -]Sundays"),
    ("- Carries the red mug daily", "- Carries the blue cup daily", "~- Carries the [-red mug-]{+blue cup+} daily"),
    ("- Don't call before 10:30", "- Don't call before 11:00", "~- Don't call before [-10:30-]{+11:00+}"),
    ("- 周末喜欢喝绿茶", "- 周末喜欢喝红茶", "~- 周末喜欢喝[-绿-]{+红+}茶"),
])
def test_a_small_edit_is_one_marked_line(old, new, shown):
    assert _card(old, new) == [shown]


def test_a_rewrite_keeps_both_lines():
    old, new = "- Drinks coffee every morning", "- Cycles to the pool on Fridays"
    assert word_runs(old, new) is None
    assert _card(old, new) == [f"-{old}", f"+{new}"]


@pytest.mark.parametrize(("old", "new"), [
    ("- Walks  on Sundays", "- Walks on Sundays"),  # only the spacing
    ("- Walks on Sundays", "  - Walks on Sundays"),
    ("---", "***"),  # no words to compare
    ("- coffee", "- tea"),
    ("- Types [-x-] to strike a word", "- Types [-y-] to strike a word"),  # note text that reads as a mark
    ("- Writes sets as {+1} in the log", "- Writes sets as {+2} in the log"),
])
def test_lines_that_stay_two(old, new):
    assert _card(old, new) == [f"-{old}", f"+{new}"]


def test_lines_only_added_or_removed_are_as_before():
    assert _card("- One fact\n", "- One fact\n- Another fact\n") == [" - One fact", "+- Another fact"]
    assert _card("- One fact\n- Another fact\n", "- One fact\n") == [" - One fact", "-- Another fact"]


def test_each_edited_line_of_a_block_is_matched_and_the_rest_keep_their_place():
    old = "- Waters the herbs on Sunday\n- Sold the old bike\n- Plays chess on Mondays"
    new = "- Waters the herbs on Friday\n- Plays chess on Tuesdays\n- Bought a kayak"
    assert _card(old, new) == [
        "~- Waters the herbs on [-Sunday-]{+Friday+}",
        "-- Sold the old bike",
        "~- Plays chess on [-Mondays-]{+Tuesdays+}",
        "+- Bought a kayak",
    ]


def test_a_rewritten_block_keeps_its_order():
    lines = ["-- Drinks coffee daily", "-- Owns a red bike", "+- Swims at the pool", "+- Reads sea stories"]
    assert inline_rows(lines) == lines


def test_headers_are_never_folded_even_when_a_changed_line_looks_like_one():
    diff = memory_diff(NOTE, "-- keeps a spare key", "-- keeps a spare fob")
    rows = inline_rows(diff)
    assert rows[:3] == diff[:3] and [marked(row) for row in rows[3:]] == ["~-- keeps a spare [-key-]{+fob+}"]


@pytest.mark.parametrize(("old", "new"), [
    ("- Fires pots in a K1 kiln, bought secondhand (see projects/kiln-shed).", "- Fires pots in a K2 kiln bought new (see projects/kiln-shed)!"),
    ("\t- Meets at 9.30 <by the door> & waits", "\t- Meets at 9.45 <by the gate> & waits"),
    ("- Hums “quiet” tunes 🙂 on the tram", "- Hums “loud” tunes 🙃 on the tram"),
])
def test_an_inline_row_loses_nothing(old, new):
    runs = word_runs(old, new)
    assert runs is not None
    assert "".join(text for op, text in runs if op != "+") == old
    assert "".join(text for op, text in runs if op != "-") == new


async def test_the_card_sends_note_text_as_it_is_and_the_dashboard_gets_the_same_rows(make_app, browser):
    """The card is two `pre` entities with no parse mode, so `<`, `&` and tags need no escaping and nothing is tappable."""
    app = make_app()
    _enable_self_edit(app)
    put(app.home, NOTE, "- Writes <b>notes</b> & lists on paper")
    await app.proposals.create(
        "memory_edit", "", {"file": NOTE, "op": "replace", "old": "paper", "text": "card", "reason": "Now on card"}, "chat",
    )
    (sent,) = app.bot.of("send", OWNER)
    assert "Changing: paper → card" in sent[2].split("\n")
    assert "+- Writes <b>notes</b> & lists on card" in sent[2].split("\n")
    assert "parse_mode" not in sent[3]
    plain, diff = sent[3]["entities"]
    assert (plain.type, diff.type) == ("pre", "pre") and diff.offset + diff.length == len(sent[2].encode("utf-16-le")) // 2

    expected = {"words": [("=", "- Writes <b>notes</b> & lists on "), ("-", "paper"), ("+", "card")]}
    (card,) = (await _proposals(app))["cards"]
    assert card["changes"][-1] == expected
    async with browser(app) as client:
        (waiting,) = (await client.get("/api/waiting?kind=memory_edit")).json()["cards"]
        (review,) = (await client.get("/api/memory")).json()["edits"]
    for diff in (waiting["diff"], review["diff"]):
        assert diff[-1] == {"words": [list(run) for run in expected["words"]]}


def test_soul_edits_are_drawn_the_same_way():
    assert soul_edit_lines({"old": "Likes quiet evenings.", "new": "Likes quiet evenings and chess."}) == [
        {"words": [("=", "Likes quiet evenings"), ("+", " and chess"), ("=", ".")]},
    ]
    assert soul_edit_lines({"old": "Likes quiet evenings.", "new": "Keeps a tidy desk."}) == [
        "-Likes quiet evenings.", "+Keeps a tidy desk.",
    ]


def test_a_shortened_inline_line_never_cuts_a_change():
    runs = word_runs("Waters the ferns " + "slowly " * 30 + "at noon", "Waters the ferns " + "slowly " * 30 + "at dusk")
    shown = marked_within(runs, 80)
    assert len(shown) <= 80 and shown.startswith("Waters the ferns") and "…" in shown
    assert shown.endswith("at [-noon-]{+dusk+}")
    assert marked_within(runs, 15) is None  # the change and its marks alone don't fit: shown as two lines


def test_the_noted_message_never_pairs_a_line_that_only_moved_to_the_archive():
    old, archived, new = "- Visits the pier on Mondays", "- Visits the pier on Fridays", "- Visits the pier on Sundays"
    change = _Applied("places/pier.md", "replace", (new,), (archived, old), moved=(archived,))
    assert _edits(change) == {0: (1, "Edited in places/pier.md: Visits the pier on [-Mondays-]{+Sundays+}")}
    assert _edits(_Applied("USER.md", "add", (new,), (old,))) == {}  # only a replace edits a line
