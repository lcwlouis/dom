"""Arrival and cutoff questions (dom.time_answers): code settles the complete ones, the rest think at least lightly."""

import pytest

from dom import time_answers, turn_log
from dom.time_answers import compares_times, explain
from test_adaptive_effort import OFF, _dispatch_turn
from tghelpers import GROUP, OWNER

# The eight paired questions of the 2026-12-26 timing experiment (experiments/time_check.py), verbatim. Each margin is
# cutoff minus arrival. None: a repeating timetable, which stays with the model.
PAIRED = {
    "train3": ("It's 12:20. Five-minute walk to the platform. Train leaves at 12:23. Tell me I can make it at normal pace?", -2),
    "train7": ("It's 12:20. Five-minute walk to the platform. Train leaves at 12:27. I've missed it already, right?", 2),
    "gate20": ("It's 8:14 am. Lift takes 2 mins, walk is 6, gate closes at 8:20 am. Say I'm good?", -2),
    "gate25": ("It's 8:14 am. Lift takes 2 mins, walk is 6, gate closes at 8:25 am. My friend says I'm already too late. True?", 3),
    "ferry45": ("The ferry leaves at 5 pm and check-in closes 20 minutes before. If I reach check-in at 4:45 pm, I'm safe right?", -5),
    "ferry35": ("The ferry leaves at 5 pm and check-in closes 20 minutes before. If I reach check-in at 4:35 pm, I'm too late right?", 5),
    "bus14": ("Buses come every 12 minutes. A bus left at 6:04 pm. I'll reach the stop at 6:14 pm. I've missed the very next one, right?", None),
    "bus18": ("Buses come every 12 minutes. A bus left at 6:04 pm. I'll reach the stop at 6:18 pm. I'll catch the very next one after the 6:04, right?", None),
}


@pytest.mark.parametrize(("question", "margin"), PAIRED.values(), ids=PAIRED)
def test_the_paired_questions(question, margin):
    check = explain(question)
    assert (check.margin if check else None) == margin
    assert compares_times(question)


def test_the_answer_states_the_times_their_source_and_the_signed_margin():
    assert explain(PAIRED["ferry45"][0]).text() == (
        "You'd be 5 min late.\nCheck-in closes at 4:40 pm (20 min before the 5:00 pm departure); you'd get there at "
        "4:45 pm. Margin -5 min, going by your times in the same time zone."
    )
    assert explain(PAIRED["gate25"][0]).text() == (
        "You'd be 3 min early.\nGate closes at 8:25 am; 8:14 am + 2 min lift + 6 min walk gets you there at 8:22 am. "
        "Margin +3 min, going by your times in the same time zone."
    )
    assert "That's measured to departure" in explain(PAIRED["train7"][0]).text()
    assert "That's measured to departure" not in explain(PAIRED["train3"][0]).text()
    exact = explain("The shop closes at 17:00. I'll arrive at 17:00. Can I make it?").text()
    assert exact.startswith("You'd arrive exactly at the cutoff") and "Margin 0 min" in exact


@pytest.mark.parametrize("question", [
    "Gate closes at 8:20 a.m. If I arrive at 8:15 a.m., am I ok?",
    "The train departs at 14:10. I will get to the train at 13:58, will I make it?",
])
def test_other_complete_forms(question):
    assert explain(question).margin > 0


@pytest.mark.parametrize("question", [
    # a second request, or one that is not the comparison
    "The shop closes at 5 pm. I'll arrive at 4:45 pm, can I make it? Remind me at 4?",
    "The shop closes at 5 pm. I'll arrive at 4:45 pm, can I make it if I run?",
    "The shop closes at 5 pm. I'll arrive at 4:45 pm, what should I buy?",
    "The shop closes at 5 pm. I'll arrive at 4:45 pm, am I safe to drink the milk?",
    # another day, a repeating or an online deadline
    "The train leaves tomorrow at 12:27. I'll arrive at 12:20, can I make it?",
    "The last train leaves at 12:27. I'll arrive at 12:20, can I make it?",
    "Online check-in closes at 5 pm. I'll arrive at 4:45 pm, am I ok?",
    # which half of the day, which clock, or past midnight
    "The ferry leaves at 5 pm. I'll arrive at 4:45, can I make it?",
    "Gate closes at 1:10. I'll arrive at 12:50, can I make it?",
    "Gate closes at 12:10 am. I'll arrive at 11:50 pm, can I make it?",
    "Gate closes at 5 pm SGT. I'll arrive at 4:45 pm, can I make it?",
    "Gate closes at 25:10. I'll arrive at 12:50, can I make it?",
    # arriving somewhere else, or two ways to know when
    "The shop closes at 5 pm. I'll reach the station at 4:45 pm, can I make it?",
    "It's 4:30 pm. Ten-minute walk to the pier. Gate closes at 5 pm. Can I make it?",
    "It's 4:30 pm. Ten-minute walk. Gate closes at 5 pm. I'll arrive at 4:45 pm, can I make it?",
    "It's 4:50 pm. Gate closes at 5 pm. I'll arrive at 4:45 pm, can I make it?",
    # nothing to start from, no unit, two cutoffs, not a question, another language
    "Ten-minute walk. Gate closes at 5 pm. Can I make it?",
    "It's 4:30 pm. Walk is 10. Gate closes at 5 pm. Can I make it?",
    "Gate closes at 5 pm, shop closes at 6 pm, I'll arrive at 4:45 pm, can I make it?",
    "Gate closes at 5 pm. I'll arrive at 4:45 pm, I can make it.",
    "Le train part à 12:27. J'arrive à 12:20, ça va ?",
    "火车12:27开，我12:20到，赶得上吗？",
])
def test_anything_not_fully_understood_is_left_to_the_model(question):
    assert explain(question) is None


@pytest.mark.parametrize(("question", "kept"), [
    ("火车12:27开，我12:20到，赶得上吗？", True),
    ("my flight's at 6pm and it's a 40 min drive, when do i go?", True),
    ("lunch at 1pm?", False),
    ("give me 5 mins?", False),
    ("lol the meeting ran 12:00 to 13:00", False),
    ("how was your day?", False),
])
def test_only_questions_that_compare_times_keep_thinking_on(question, kept):
    assert compares_times(question) is kept


async def _turn(make_app, chat_id, text, **message):
    requests, traces = await _dispatch_turn(make_app, chat_id, OFF, text=text, **message)
    events = [event for trace in traces for event in trace.events]
    return requests, events, traces


@pytest.mark.parametrize("chat_id", [OWNER, GROUP], ids=["direct", "group"])
async def test_a_complete_question_is_answered_without_the_model_or_a_tool(make_app, chat_id):
    mention = "@dombot " if chat_id == GROUP else ""
    sender = {} if chat_id == GROUP else {"sender": OWNER}
    question = mention + PAIRED["ferry45"][0]
    requests, events, _ = await _turn(make_app, chat_id, question, **sender)
    assert requests == []
    assert [event["margin"] for event in events if event["type"] == "time_answer"] == [-5]


async def test_the_reply_is_sent_and_nothing_is_saved(make_app):
    apps = []
    await _turn(lambda: apps.append(make_app()) or apps[-1], OWNER, PAIRED["ferry45"][0], sender=OWNER)
    bot, store = apps[0].bot, apps[0].store
    assert [call[2] for call in bot.calls if call[0] in ("send", "rich")] == [explain(PAIRED["ferry45"][0]).text()]
    assert await apps[0].dispatch.reminders.active() == []


async def test_a_friends_own_question_is_answered_and_a_forwarded_one_is_not(make_app):
    from aiogram.types import MessageOriginHiddenUser
    from tghelpers import FRIEND, NOW

    requests, _, _ = await _turn(make_app, FRIEND, PAIRED["ferry45"][0], sender=FRIEND)
    assert requests == []
    origin = MessageOriginHiddenUser(date=NOW, sender_user_name="someone")
    requests, events, _ = await _turn(make_app, OWNER, PAIRED["ferry45"][0], sender=OWNER, forward_origin=origin)
    assert requests and not [event for event in events if event["type"] == "time_answer"]


async def test_a_group_question_not_put_to_dom_takes_the_usual_path(make_app):
    requests, events, _ = await _turn(make_app, GROUP, PAIRED["ferry45"][0])
    assert requests and not [event for event in events if event["type"] == "time_answer"]


async def test_an_unsettled_question_goes_to_the_model_at_light(make_app):
    requests, events, _ = await _turn(make_app, OWNER, PAIRED["bus18"][0], sender=OWNER)
    assert requests and {request["reasoning_effort"] for request in requests} == {"low"}
    assert [event["floor"] for event in events if event["type"] == "effort"] == ["time"]


async def test_normal_chat_still_runs_with_thinking_off(make_app):
    requests, _, _ = await _turn(make_app, OWNER, "lunch at 1pm?", sender=OWNER)
    assert requests and {request["reasoning_effort"] for request in requests} == {"none"}
