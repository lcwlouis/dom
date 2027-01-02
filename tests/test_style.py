"""dom.style: the dash rewrite, the room's register, the reply gates and the tell scorer (synthetic text only)."""

import ast
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dom import style
from dom.actions import MAX_BUBBLES, Actions
from dom.agent import parse_actions
from dom.style import BASELINE, Line, RoomStyle, room_line, scrub_dashes, tells, too_long

T0 = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)


# ---- scrub_dashes ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, scrubbed", [
    ("pages 3–5", "pages 3-5"),
    ("from 10 — 12 tonight", "from 10-12 tonight"),
    ("Jan–Mar", "Jan-Mar"),
    ("leave Mon 28–Thu 31 Dec", "leave Mon 28 to Thu 31 Dec"),
    ("28 Dec – Fri 1 Jan, then Mon – Wed", "28 Dec to Fri 1 Jan, then Mon to Wed"),
    ("it's Mon 28 — Tuesday is out", "it's Mon 28. Tuesday is out"),
    ("i was tired — so tired", "i was tired, so tired"),
    ("i was tired—so tired", "i was tired, so tired"),
    ("i was tired — Then I slept all day", "i was tired. Then I slept all day"),
    ("i was tired — I slept all day", "i was tired, I slept all day"),
    ("so — I'm out", "so, I'm out"),
    ("the food — honestly — was great", "the food, honestly, was great"),
    ("wait, — no", "wait, no"),
    ("really?— Yes", "really? Yes"),
    ("hmm... ok — fine", "hmm... ok, fine"),
    ("i was gonna—", "i was gonna..."),
    ("— first\n— second", "- first\n- second"),
    ("no dash here, just - a hyphen", "no dash here, just - a hyphen"),
    # A minus sign stays a minus (B1), and a range reads past a unit or a currency sign.
    ("it's –5 outside", "it's -5 outside"),
    ("balance: –20", "balance: -20"),
    ("it went (–3) today", "it went (-3) today"),
    ("$5 — $10", "$5-$10"),
    ("5% — 10%", "5%-10%"),
    ("call 555‒1234", "call 555-1234"),  # a figure dash (N1)
    # N1: a non-breaking space, a Windows line end and a spaced run of dashes.
    ("i was tired\u00a0— so tired", "i was tired, so tired"),
    ("i was tired —\u00a0so tired", "i was tired, so tired"),
    ("i was gonna —\r\nanyway", "i was gonna...\r\nanyway"),
    ("hmm — — ok", "hmm, ok"),
    ("hmm —— ok", "hmm, ok"),
])
def test_dashes_are_rewritten_the_way_the_room_types(text, scrubbed):
    assert scrub_dashes(text) == scrubbed
    assert not any(dash in scrub_dashes(text) for dash in style.DASHES)


def test_code_spans_code_blocks_and_links_are_left_alone():
    text = "see `a—b` and https://example.test/a—b — ok\n```\nx — y\n```"
    assert scrub_dashes(text) == "see `a—b` and https://example.test/a—b, ok\n```\nx — y\n```"


@pytest.mark.parametrize("link", ["www.example.test/a–b", "example.test/a–b", "sub.example.test/x—y?q=1–2", "www.x–y.test"])
def test_links_without_a_scheme_are_left_alone(link):
    assert scrub_dashes(f"look at {link} — nice") == f"look at {link}, nice"
    assert scrub_dashes(f"({link})") == f"({link})"


def test_every_model_composed_reply_is_scrubbed_but_built_actions_are_not():
    parsed = parse_actions('{"bubbles": [{"text": "sure — on it"}, {"text": "2–3 days"}]}')
    assert [b.text for b in parsed.bubbles] == ["sure, on it", "2-3 days"]
    built = Actions(bubbles=[{"text": "a fixed line — as written"}])  # fixed lines and /relay are built directly
    assert built.bubbles[0].text == "a fixed line — as written"


# ---- the bubble cap ----------------------------------------------------------------------------------------------

def test_the_bubble_cap_folds_the_tail_like_the_model_answer_cap():
    actions = Actions(bubbles=[{"text": "one", "reply_to": 7}, {"text": "two"}, {"text": "three"}])
    capped = actions.capped(2)
    assert [b.text for b in capped.bubbles] == ["one", "two\n\nthree"]
    assert capped.bubbles[0].reply_to == 7
    assert capped.bubbles[1].reply_to is None and capped.bubbles[1].delete_after is None


def test_a_joined_bubble_keeps_its_reply_link_and_unsends_only_when_all_would():
    """N2: the joined bubble is the first one it joins, extended: its reply link, and an unsend timer only when every
    bubble joined had one (the earliest)."""
    actions = Actions(bubbles=[
        {"text": "one"}, {"text": "two", "reply_to": 9, "delete_after": 20}, {"text": "three", "delete_after": 5},
    ])
    joined = actions.capped(2).bubbles[1]
    assert (joined.text, joined.reply_to, joined.delete_after) == ("two\n\nthree", 9, 5)
    partly = Actions(bubbles=[{"text": "one"}, {"text": "two", "delete_after": 20}, {"text": "three"}]).capped(2)
    assert partly.bubbles[1].delete_after is None
    folded = Actions(bubbles=[{"text": str(n), "reply_to": n + 1, "delete_after": 10} for n in range(6)])
    assert (folded.bubbles[-1].reply_to, folded.bubbles[-1].delete_after) == (4, 10)  # the model answer cap too
    assert actions.capped(3) is actions
    assert style.bubble_limit("you ok?", MAX_BUBBLES) == 2
    assert style.bubble_limit("when do we meet? and where?", MAX_BUBBLES) == MAX_BUBBLES


def test_the_model_answer_cap_is_unchanged():
    actions = Actions(bubbles=[{"text": str(n)} for n in range(6)])
    assert [b.text for b in actions.bubbles] == ["0", "1", "2", "3\n\n4\n\n5"]


# ---- too_long ----------------------------------------------------------------------------------------------------

ROOM = RoomStyle(median_length=30, single_share=0.8, capital_share=0.6, particle_rate=1.0)


def test_too_long_is_twice_the_longer_of_the_room_and_the_message_answered():
    long_room = RoomStyle(median_length=50, single_share=0.8, capital_share=0.6, particle_rate=1.0)
    assert not too_long(["x" * 100], "ok", long_room)  # 2 x 50
    assert too_long(["x" * 101], "ok", long_room)
    assert too_long(["x" * 60, "y" * 41], "ok", long_room)  # bubbles count together
    answered = "a" * 50
    assert not too_long(["x" * 100], answered, ROOM)
    assert too_long(["x" * 101], answered, ROOM)
    assert not too_long(["x" * 100], "ok", ROOM, factor=4)


def test_a_real_question_may_get_a_long_answer():
    question = "what time does the thing start tomorrow, and where?"  # 40 characters or more, with a question mark
    assert len(question) >= style.LONG_QUESTION
    assert not too_long(["x" * 500], question, ROOM)
    assert too_long(["x" * 500], "where?", ROOM)  # a short question is not exempt


@pytest.mark.parametrize("ask", [
    "tell me everything", "explain how the booking works", "walk me through it", "Tell me more", "break it down for me",
    "how does it work", "give me the rundown", "can you explain why", "ok. describe the place", "pls elaborate",
    "how does cpf top up work",
])
def test_a_request_for_detail_may_get_a_long_answer_without_a_question_mark(ask):
    """S2: asking for detail is not only a question mark."""
    assert not too_long(["x" * 500], ask, ROOM)


@pytest.mark.parametrize("said", [
    "ok", "go over there", "lol nice", "it was fine", "tell me about it", "i can't explain it lol", "hard to describe",
    "ate the whole thing", "i had to go through it", "go over the bridge", "no details on that yet",
    "tell me all the time", "how does he work so much",
])
def test_a_short_message_that_asks_for_nothing_still_gets_put_back(said):
    assert too_long(["x" * 500], said, ROOM)


def test_every_message_answered_counts_together():
    """S2: a burst of messages is answered as one: its questions summed, its length joined."""
    burst = "\n".join(["how was the trip", "and the food?", "and the hotel?"])
    assert style.bubble_limit(burst, MAX_BUBBLES) == MAX_BUBBLES
    assert not too_long(["x" * 80], burst, ROOM)  # twice the burst, not twice "and the hotel?"


def test_the_length_note_gives_sizes_in_words():
    note = style.length_request(["one two three four five six seven eight"], "how was it today", ROOM)
    assert note == (
        "messages here run about 6 words; yours is 8. Say it in about that, one message, unless they asked for the detail. "
        'Keep any "maybe" or "looks like", and your closing question if you asked one.'
    )
    long_answered = "so i went to the market and the queue was really long today"
    note = style.length_request(["x " * 40], long_answered, ROOM)
    assert note.startswith("what you're answering is about 13 words; yours is 40.")


# ---- repeated_bits -----------------------------------------------------------------------------------------------

def test_a_phrase_used_twice_lately_is_a_repeat():
    recent = ["no hands to hold a fork lol", "i have no hands to hold a fork", "sure"]
    assert "hands to hold" in style.repeated_bits("sadly no hands to hold a fork", recent)
    assert style.repeated_bits("sadly no hands to hold a fork", recent[:1]) == []  # once is fine


def test_stop_word_phrases_are_not_bits():
    recent = ["i don't know what you mean", "and then i was like", "i don't know what to say"]
    assert style.repeated_bits("i don't know what it is", recent) == []
    assert style.repeated_bits("and then i went", recent) == []


def test_a_bit_needs_two_words_that_are_not_stop_words():
    """S3: "a lot of" is how people talk, not a bit."""
    recent = ["there's a lot of rain", "a lot of people came", "honestly a lot of it"]
    assert style.repeated_bits("wow a lot of food", recent) == []
    recent = ["no spare hands here", "i have no spare hands", "sure"]
    assert style.repeated_bits("sadly no spare hands", recent) == ["no spare hands"]


def test_the_topic_of_the_chat_is_never_a_bit():
    """S3: what the messages answered talk about can come up in every reply."""
    recent = ["meet at the hawker centre", "the hawker centre was packed", "near the hawker centre then"]
    assert style.repeated_bits("ok see you at the hawker centre", recent) != []
    assert style.repeated_bits("ok see you at the hawker centre", recent, topic="going to the Hawker Centre later?") == []


# ---- RoomStyle ---------------------------------------------------------------------------------------------------

def said(texts, who="human", sender=1, chat="-1", start=T0, step=timedelta(minutes=10)):
    return [Line(who=who, sender=sender, text=t, at=start + n * step, chat=chat) for n, t in enumerate(texts)]


def test_the_room_is_measured_on_its_humans_only():
    lines = said(["Hello there friend"] * 20) + said(["x" * 300] * 30, who="dom", sender=None) + said(
        ["y" * 300] * 30, who="bot", sender=9)
    room = style.measure_room(lines)
    assert room.median_length == len("Hello there friend") and room.capital_share == 1
    assert room.single_share == 1 and room.measured == 20


def test_a_burst_from_one_person_is_one_turn():
    burst = said(["a", "b", "c"], step=timedelta(seconds=20))
    other = said(["d"], sender=2, start=T0 + timedelta(minutes=2))
    later = said(["e"], start=T0 + timedelta(hours=1))
    assert [len(t) for t in style.turns(burst + other + later)] == [3, 1, 1]


def test_a_room_needs_fifteen_messages_to_be_measured():
    assert style.measure_room(said(["Short one"] * 14)) is None
    assert style.measure_room(said(["Hi"] * 15)).measured == 15


def test_the_room_line_describes_and_never_instructs():
    assert room_line(BASELINE) == (
        "this room: short messages (about 30 characters), mostly one at a time, usually capitalised, Singlish "
        "particles rare, laughs with lol."
    )
    loud = RoomStyle(median_length=120, single_share=0.2, capital_share=0.1, particle_rate=40, laughs={"haha": 0.5})
    line = room_line(loud)
    assert "long messages" in line and "several in a row" in line and "usually lowercase" in line
    assert "particles common" in line and "laughs with haha" in line


# ---- tells -------------------------------------------------------------------------------------------------------

def test_tells_on_a_fixture_with_known_rates():
    lines = []
    at = T0
    for n in range(10):
        human = "hey" if n % 2 else "Did you eat yet lah"
        lines.append(Line("human", 1, human, at, "-1"))
        at += timedelta(minutes=1)
        if n < 4:  # four replies of two bubbles: a dash and a trailing skull, then a bit
            lines.append(Line("dom", None, "ok — sure 💀", at, "-1"))
            lines.append(Line("dom", None, "yeah lol no spare hands here", at + timedelta(seconds=5), "-1"))
        else:
            lines.append(Line("dom", None, "Yes", at, "-1"))
        at += timedelta(minutes=10)
    scores = tells(lines)
    assert scores["dom_messages"] == 14 and scores["room_messages"] == 10
    assert scores["dom_dash_rate"] == pytest.approx(4 / 14)
    assert scores["room_dash_rate"] == 0
    assert scores["dom_messages_per_turn"] == pytest.approx(14 / 10)
    assert scores["room_messages_per_turn"] == 1
    assert scores["dom_trailing_skull"] == pytest.approx(4 / 14)
    assert scores["dom_laugh_lol"] == pytest.approx(4 / 14)
    assert scores["room_particles_per_100"] == 50
    assert scores["dom_lowercase_start"] == pytest.approx(8 / 14)
    assert scores["room_lowercase_start"] == pytest.approx(0.5)
    assert scores["lowercase_start_delta"] == pytest.approx(8 / 14 - 0.5)
    assert scores["replies_measured"] == 10
    assert scores["median_reply_to_short"] is not None
    assert scores["top_phrase_per_day"] == 4  # "no spare hands", in each of the four replies
    assert scores["recycled_rate"] == pytest.approx(2 / 14)  # the third and fourth time
    assert all(isinstance(v, (int, float)) or v is None for v in scores.values())  # numbers only


def test_the_scorer_leaves_the_topic_alone_as_the_gate_does():
    lines, at = [], T0
    for _ in range(4):
        lines.append(Line("human", 1, "how's the hawker centre food", at, "-1"))
        lines.append(Line("dom", None, "yeah the hawker centre food, so good", at + timedelta(seconds=30), "-1"))
        at += timedelta(hours=1)
    assert tells(lines)["recycled_rate"] == 0
    off_topic = [Line(line.who, line.sender, "hey" if line.who == "human" else line.text, line.at, line.chat) for line in lines]
    assert tells(off_topic)["recycled_rate"] == 0.5  # the third and fourth time, with nothing asked about it


def test_length_correlation_follows_the_answered_message():
    lines, at = [], T0
    for size in (5, 10, 20, 40, 80):
        lines.append(Line("human", 1, "a" * size, at, "-1"))
        lines.append(Line("dom", None, "b" * size, at + timedelta(seconds=30), "-1"))
        at += timedelta(hours=1)
    scores = tells(lines)
    assert scores["length_correlation"] == pytest.approx(1)
    assert scores["median_reply_ratio"] == 1


def test_no_dash_in_the_model_facing_text():
    """P1: the room never typed an em or en dash, so no prompt the model reads shows one."""
    from dom import prompt
    from dom.tools import core_tools

    for text in (prompt.FRAME, prompt.REPORT_FRAME, prompt.MACHINERY_RULE):
        assert not any(dash in text for dash in style.DASHES)
    for tool in core_tools():
        assert not any(dash in str(tool.openai_schema()) for dash in style.DASHES), tool.name
    # Turn-note strings, the capability sheet, tool descriptions and results, and the starter home: the source holds
    # none outside the few files that match dashes on purpose or show them only on the owner's own screens, neither
    # typed nor as an escape ("\\u2014") in a string. A regular expression's source may match one.
    root = Path(prompt.__file__).parent
    allowed = {"style.py", "notice.py", "memory_pass.py", "web/shared.py", "telegram/owner.py"}
    found = [
        str(path.relative_to(root)) for path in root.rglob("*")
        if path.is_file() and path.suffix in (".py", ".md", ".txt", ".toml", ".json")
        and "static" not in path.parts and str(path.relative_to(root)) not in allowed
        and (any(dash in path.read_text(encoding="utf-8") for dash in style.DASHES)
             or path.suffix == ".py" and _escaped_dashes(path.read_text(encoding="utf-8")))
    ]
    assert found == []


_ESCAPED_DASH = re.compile(r"\\(?:u201[2-5]|N\{(?:(?:FIGURE|EN|EM) DASH|HORIZONTAL BAR)\})", re.IGNORECASE)


def _escaped_dashes(source: str) -> list[str]:
    """The string literals in `source` that write a dash as an escape, leaving out a regular expression's source (the
    pattern given to a re function)."""
    if not _ESCAPED_DASH.search(source):
        return []
    tree = ast.parse(source)
    patterns = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "re" and node.args):
            patterns |= {id(n) for n in ast.walk(node.args[0])}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in patterns:
            segment = ast.get_source_segment(source, node) or ""
            if _ESCAPED_DASH.search(segment):
                found.append(segment)
    return found


def test_the_dash_scan_catches_an_escaped_dash_but_not_a_pattern():
    assert _escaped_dashes('NOTE = "wait \\u2014 no"')
    assert _escaped_dashes('NOTE = "wait \\N{EM DASH} no"')
    assert _escaped_dashes('NOTE = f"wait \\u2012 {x}"')
    assert not _escaped_dashes('PATTERN = re.compile(r"[,\\u2014\\u2013]")')
    assert not _escaped_dashes('NOTE = "wait, no"')


def test_a_short_reply_is_never_put_back():
    assert not too_long(["x" * 79], "ok", ROOM)  # over twice the room, but nothing worth cutting
    assert too_long(["x" * 80], "ok", ROOM)


@pytest.mark.parametrize("ask", [
    "gimme an itinerary for penang", "gimme ideas", "plan our saturday", "can you plan a day out for us",
    "list the options", "pls recommend a few lunch places", "give me a list of things to pack", "make me a plan for revision",
    "itinerary for bangkok pls", "suggest something to cook", "i need some ideas for her birthday",
    "gimme a full 3 day itinerary", "gimme the options", "gimme some recs", "send me the list", "can u recommend a film",
    "we need a plan for saturday", "can you get me a recipe",
])
def test_asking_for_a_plan_or_a_list_is_asking_for_detail(ask):
    assert style.asks_for_detail(ask)


@pytest.mark.parametrize("said", [
    "gimme a sec", "gimme a minute lol", "i plan to sleep", "that list was long", "the plan changed", "no ideas left",
    "our itinerary was packed",
    "gimme that lol", "gimme a break", "i want the same list", "send the list later", "did you get the plan",
    "i get some steps in", "plan the wedding is stressful", "he can recommend", "that would suggest he lied",
])
def test_talk_about_a_plan_asks_for_nothing(said):
    assert not style.asks_for_detail(said)


def test_the_length_note_keeps_the_hedges_and_a_closing_question():
    note = style.length_request(["x " * 40], "how was it", ROOM)
    assert '"maybe"' in note and '"looks like"' in note and "closing question" in note


@pytest.mark.parametrize(("text", "asked"), [
    ("what is this", True), ("is that a heron", True), ("where's that", True), ("nice one?", True),
    ("look at this lol", False), ("so pretty", False), ("what bird is this", True), ("whats this", True),
    ("what kind of bird", True), ("is ok", False), ("how nice", False), ("what a day", False), ("do it", False),
    ("can", False),
])
def test_a_question_is_told_with_or_without_its_mark(text, asked):
    assert style.is_question(text) is asked
