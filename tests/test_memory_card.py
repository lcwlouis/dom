"""The memory-edit card the owner approves in Telegram: a plain summary of what changes, then the diff as a `diff` code
block with at most one unchanged line around each change. All note text is made up."""

from __future__ import annotations

from dom.memory_edit import PROPOSE_MEMORY_EDIT_TOOL, card_text
from dom.telegram.format import format_text
from test_memory_edit import _ctx, _enable_self_edit
from test_traits import put
from tghelpers import OWNER

HEADING = "private/NOTES.md: Moved out"
OLD = "\n".join([
    "- Likes oat milk",
    "- Parks the car at Level 3, pillar B {entities place:harbour-mall}",
    "- Waters the ferns on Sunday",
    "- Keeps a spare key with Sam",
    "- Reads before bed",
    "- Runs on Friday",
])


def _card(new: str, old: str = OLD) -> tuple[str, str]:
    text, start = card_text(HEADING, {"file": "private/NOTES.md", "old": old, "new": new})
    return text[:start].rstrip("\n"), text[start:]


def test_a_removed_line_is_named_and_shown_with_one_line_of_context_each_side():
    new = OLD.replace("- Parks the car at Level 3, pillar B {entities place:harbour-mall}\n", "")
    head, diff = _card(new)
    assert head == f"{HEADING}\n\nRemoving: Parks the car at Level 3, pillar B"
    assert diff.split("\n") == [
        " - Likes oat milk",
        "-- Parks the car at Level 3, pillar B",
        " - Waters the ferns on Sunday",
    ]


def test_an_added_line_is_named():
    head, diff = _card(OLD + "\n- Plays chess on Monday {entities person:12}")
    assert head.endswith("\n\nAdding: Plays chess on Monday")
    assert diff.split("\n") == [" - Runs on Friday", "+- Plays chess on Monday"]


def test_a_small_edit_names_the_words_that_change():
    head, diff = _card(OLD.replace("Level 3", "Level 5"))
    assert head.endswith("\n\nChanging: 3 → 5")
    assert "-- Parks the car at Level 3, pillar B" in diff.split("\n")
    assert "+- Parks the car at Level 5, pillar B" in diff.split("\n")


def test_a_rewrite_shows_both_lines_and_a_tag_only_change_says_so():
    head, _ = _card(OLD.replace("Reads before bed", "Plays the cello at lunchtime"))
    assert head.endswith("\n\nChanging: Reads before bed → Plays the cello at lunchtime")
    head, diff = _card(OLD.replace(" {entities place:harbour-mall}", " {entities place:harbour-mall|place:home}"))
    assert head.endswith("\n\nChanging the tags on: Parks the car at Level 3, pillar B")
    assert "{entities" not in head + diff


def test_several_changes_are_counted_and_far_apart_hunks_are_split_with_a_bare_marker():
    new = OLD.replace("- Likes oat milk\n", "").replace("\n- Runs on Friday", "")
    head, diff = _card(new)
    assert head.endswith("\n\nRemoving 2 lines")
    assert diff.split("\n") == ["-- Likes oat milk", " - Parks the car at Level 3, pillar B", "@@",
                                " - Reads before bed", "-- Runs on Friday"]


def test_the_summary_line_stays_short():
    long = "- " + "word " * 200
    head, _ = _card(f"{OLD}\n- tail", old=f"{OLD}\n{long}")
    assert len(head) < 700 and "…" in head


def test_the_card_is_a_plain_block_then_a_diff_block_that_fit_telegram():
    text, start = card_text(HEADING, {"file": "private/NOTES.md", "old": OLD, "new": OLD.replace("Level 3", "Level 5")})
    (chunk,) = format_text(text, literal=True, code=(start, "diff"))
    shown, entities = chunk
    first, second = entities
    assert (first.type, first.language, second.type, second.language) == ("pre", None, "pre", "diff")
    assert first.offset == 0 and shown[second.offset - 1] == "\n" and second.offset + second.length == len(shown)


async def test_the_telegram_card_sends_the_diff_block_with_its_buttons(make_app):
    app = make_app()
    _enable_self_edit(app)
    put(app.home, "private/NOTES.md", OLD)
    await PROPOSE_MEMORY_EDIT_TOOL.handler(
        {"file": "private/NOTES.md", "op": "remove", "old": "Parks the car at Level 3, pillar B", "reason": "Moved out"},
        _ctx(app),
    )
    (sent,) = app.bot.of("send", OWNER)
    text, entities = sent[2], sent[3]["entities"]
    assert "Removing: Parks the car at Level 3, pillar B" in text and "{entities" not in text and "@@" not in text
    assert [(e.type, e.language) for e in entities] == [("pre", None), ("pre", "diff")]
    assert [b.text for row in sent[3]["reply_markup"].inline_keyboard for b in row][:2] == ["Approve", "Reject"]
