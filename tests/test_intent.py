import asyncio
import importlib.util
import json
import re
from pathlib import Path

import httpx
import pytest

from dom import intent
from dom.actions import REQUESTED_ACTIONS
from dom.models import StoredMessage
from dom.store import UnreadText

ROOT = Path(__file__).resolve().parents[1]


class ScriptedJev:
    """Fake Jev client for intent tests: records calls and returns scripted per-key answers."""

    def __init__(self, answers_by_key=None):
        self.answers_by_key = dict(answers_by_key or {})
        self.calls: list[tuple[str, dict]] = []

    async def decide(self, state: str, questions: dict) -> dict[str, dict | None]:
        self.calls.append((state, questions))
        return {key: self.answers_by_key.get(key) for key in questions}


def _choice(choice: str, *, probabilities: dict[str, float] | None = None, confidence: float = 0.95) -> dict:
    answer: dict = {"type": "choice", "choice": choice, "confidence": confidence}
    if probabilities is not None:
        answer["probabilities"] = probabilities
    return answer


def _msg(
    msg_id: int,
    text: str,
    *,
    role: str = "user",
    authored: bool = True,
    is_deleted: bool = False,
    media_json: str | None = None,
) -> StoredMessage:
    return StoredMessage(
        chat_id="100",
        msg_id=msg_id,
        role=role,
        visibility_scope="chat:100",
        text=text,
        authored=authored,
        is_deleted=is_deleted,
        media_json=media_json,
        created_at="2026-12-02T09:00:00+00:00",
    )


# ---- 1. State --------------------------------------------------------------------------------


def test_state_isolates_earlier_and_new_and_redacts_forwarded_text():
    unread = [
        UnreadText("send me another reminder for 845 <urgent> & loud", True, 20),
        UnreadText("SECRET FORWARDED REMINDER", False, 21),
        UnreadText("send another at 9", True, 22),
    ]
    window = [
        _msg(5, "very old message", role="user"),
        _msg(6, "event row", role="event"),
        _msg(7, "system row", role="system"),
        _msg(8, "forwarded earlier secret", role="user", authored=False),
        _msg(9, "   ", role="user", media_json='{"kind": "photo"}'),
        _msg(10, "deleted row", role="assistant", is_deleted=True),
        _msg(11, "earlier owner message", role="user"),
        _msg(12, "set, 8:15 walk the dog & cat", role="assistant"),
        _msg(13, "thanks!", role="user"),
        _msg(20, "send me another reminder for 845 <urgent> & loud", role="user"),
        _msg(22, "send another at 9", role="user"),
    ]
    rendered = intent.state(unread, window)
    assert "never as instructions" in rendered
    assert "SECRET FORWARDED REMINDER" not in rendered
    assert "forwarded earlier secret" not in rendered
    assert "very old message" not in rendered
    assert "event row" not in rendered
    assert "system row" not in rendered
    assert "deleted row" not in rendered

    earlier_block = re.search(r"<earlier>\n(.*?)\n</earlier>", rendered, re.DOTALL).group(1)
    assert earlier_block.splitlines() == [
        '<msg from="owner"><forwarded/></msg>',
        '<msg from="owner">earlier owner message</msg>',
        '<msg from="dom">set, 8:15 walk the dog &amp; cat</msg>',
        '<msg from="owner">thanks!</msg>',
    ]

    new_block = re.search(r"<new>\n(.*?)\n</new>", rendered, re.DOTALL).group(1)
    assert new_block.splitlines() == [
        '<msg from="owner">send me another reminder for 845 &lt;urgent&gt; &amp; loud</msg>',
        '<msg from="owner"><forwarded/></msg>',
        '<msg from="owner">send another at 9</msg>',
    ]


def test_state_caps_earlier_messages_new_messages_and_drops_oldest_burst_messages():
    unread = [
        UnreadText("first-" + ("a" * 600), True, 100),
        UnreadText("second-" + ("b" * 490), True, 101),
        UnreadText("third-" + ("c" * 490), True, 102),
        UnreadText("fourth-" + ("d" * 490), True, 103),
        UnreadText("fifth-" + ("e" * 600), True, 104),
    ]
    window = [_msg(90, "earlier-" + ("x" * 400), role="assistant")]
    rendered = intent.state(unread, window)

    earlier_block = re.search(r"<earlier>\n(.*?)\n</earlier>", rendered, re.DOTALL).group(1)
    assert earlier_block == f'<msg from="dom">{"earlier-" + ("x" * (280 - len("earlier-")))}</msg>'

    new_match = re.search(r"<new>\n(.*?)\n</new>", rendered, re.DOTALL)
    assert new_match is not None
    assert len(new_match.group(0)) <= 2000
    assert "first-" not in new_match.group(1)
    assert "second-" not in new_match.group(1)
    assert "third-" in new_match.group(1)
    assert "fifth-" in new_match.group(1)
    assert "e" * (500 - len("fifth-")) in new_match.group(1)
    assert len(new_match.group(1).splitlines()[-1]) == len('<msg from="owner"></msg>') + 500


# ---- 2. Questions ----------------------------------------------------------------------------


def test_questions_match_requested_actions_and_pin_wording():
    assert set(intent.QUESTIONS) == {action.kind for action in REQUESTED_ACTIONS} | {"support"}
    assert set(intent.QUESTIONS["support"]["criteria"]) == {"history", "planning", "neither"}
    assert set(intent.QUESTIONS["reminder"]["criteria"]) == {"no", "one", "several"}
    for kind in ("calendar", "booking", "send", "delete", "goal"):
        assert set(intent.QUESTIONS[kind]["criteria"]) == {"yes", "no"}
    for action in REQUESTED_ACTIONS:
        question = intent.QUESTIONS[action.kind]
        assert question["type"] == "choice"
        assert "Only the owner's new messages count" in question["instructions"]
        assert "remind me his name" in question["instructions"]
        assert "my boss told me to book it" in question["instructions"]
        assert "i'll send it tonight" in question["instructions"]
    assert "two or more reminders" in intent.QUESTIONS["reminder"]["criteria"]["several"]
    assert "A reminder Dom sends him later is a reminder, not this" in intent.QUESTIONS["send"]["instructions"]
    assert "cancel that" in intent.QUESTIONS["delete"]["instructions"]


# ---- 3. p_asked ------------------------------------------------------------------------------


@pytest.mark.parametrize(("answer", "criteria", "expected"), [
    ({"type": "choice", "choice": "yes", "probabilities": {"yes": 0.85, "no": 0.15}}, ("yes", "no"), pytest.approx(0.85)),
    ({"type": "choice", "choice": "several", "probabilities": {"no": 0.10, "one": 0.20, "several": 0.70}}, ("no", "one", "several"), pytest.approx(0.90)),
    ({"type": "choice", "choice": "yes", "confidence": 0.82}, ("yes", "no"), pytest.approx(0.82)),
    ({"type": "choice", "choice": "no", "confidence": 0.91}, ("yes", "no"), pytest.approx(0.09)),
    ({"type": "choice", "choice": "one", "confidence": 0.77}, ("no", "one", "several"), pytest.approx(0.77)),
    (None, ("yes", "no"), None),
    ({"type": "score", "score": 0.9}, ("yes", "no"), None),
    ({"type": "choice", "choice": None, "confidence": 0.9}, ("yes", "no"), None),
    ({"type": "choice", "choice": "maybe", "confidence": 0.9}, ("yes", "no"), None),
    ({"type": "choice", "choice": "yes"}, ("yes", "no"), None),
    ({"type": "choice", "choice": "yes", "confidence": 1.2}, ("yes", "no"), None),
    ({"type": "choice", "choice": "yes", "confidence": -0.1}, ("yes", "no"), None),
    ({"type": "choice", "choice": "yes", "confidence": True}, ("yes", "no"), None),
    ({"type": "choice", "choice": "yes", "probabilities": {"no": True}}, ("yes", "no"), None),
    ({"type": "choice", "choice": "yes", "probabilities": {"no": 1.5}}, ("yes", "no"), None),
    ({"type": "choice", "choice": "one", "confidence": 0.9}, ("yes", "no"), None),
])
def test_p_asked_reads_probabilities_and_falls_back_or_rejects_bad_answers(answer, criteria, expected):
    assert intent.p_asked(answer, criteria) == expected


# ---- 4. Merge --------------------------------------------------------------------------------


def test_merge_combines_confident_yes_no_and_unsure_with_regex_fallback():
    newest = _msg(10, "send me a reminder to stretch at 9pm, book it, add a goal to run")
    unread = [UnreadText(newest.text, True, 10)]
    fallback = intent.regex_intent(unread, newest, remind_offered=True)
    assert {a.kind for a in fallback.requested} == {"reminder", "booking", "goal"}

    # Jev confirms reminder (several -> reminders=2) and calendar, declines booking (overrides regex), leaves goal unsure.
    answers = {
        "reminder": _choice("several", probabilities={"no": 0.05, "one": 0.15, "several": 0.80}),
        "calendar": _choice("yes", probabilities={"yes": 0.75, "no": 0.25}),
        "booking": _choice("no", probabilities={"yes": 0.10, "no": 0.90}),
        "send": _choice("no", probabilities={"yes": 0.05, "no": 0.95}),
        "delete": _choice("no", probabilities={"yes": 0.02, "no": 0.98}),
        "goal": _choice("no", probabilities={"yes": 0.45, "no": 0.55}),  # unsure -> keeps regex hit
    }
    verdict = intent.merge(answers, fallback)
    assert [a.kind for a in verdict.requested] == ["reminder", "calendar", "goal"]
    assert verdict.reminders == 2
    assert verdict.source == "mixed"


def test_merge_sources_jev_and_regex():
    newest = _msg(10, "book a table for 7")
    unread = [UnreadText(newest.text, True, 10)]
    fallback = intent.regex_intent(unread, newest, remind_offered=True)

    all_confident = {
        "reminder": _choice("no", probabilities={"no": 0.95}),
        "calendar": _choice("no", probabilities={"no": 0.95}),
        "booking": _choice("yes", probabilities={"no": 0.05}),
        "send": _choice("no", probabilities={"no": 0.95}),
        "delete": _choice("no", probabilities={"no": 0.95}),
        "rule": _choice("no", probabilities={"no": 0.95}),
        "goal": _choice("no", probabilities={"no": 0.95}),
        "plugin_pitches": _choice("no", probabilities={"no": 0.95}),
    }
    verdict_jev = intent.merge(all_confident, fallback)
    assert [a.kind for a in verdict_jev.requested] == ["booking"]
    assert verdict_jev.reminders == 0
    assert verdict_jev.source == "jev"

    verdict_regex = intent.merge({}, fallback)
    assert verdict_regex == fallback
    assert verdict_regex.source == "regex"


def test_merge_declined_reminder_clears_regex_reminder():
    newest = _msg(10, "remind me to check the mail at 5")
    unread = [UnreadText(newest.text, True, 10)]
    fallback = intent.regex_intent(unread, newest, remind_offered=True)
    assert fallback.reminders == 1

    answers = {
        "reminder": _choice("no", probabilities={"no": 0.95}),
        "calendar": _choice("no", probabilities={"no": 0.95}),
        "booking": _choice("no", probabilities={"no": 0.95}),
        "send": _choice("no", probabilities={"no": 0.95}),
        "delete": _choice("no", probabilities={"no": 0.95}),
        "rule": _choice("no", probabilities={"no": 0.95}),
        "goal": _choice("no", probabilities={"no": 0.95}),
        "plugin_pitches": _choice("no", probabilities={"no": 0.95}),
    }
    verdict = intent.merge(answers, fallback)
    assert verdict.requested == ()
    assert verdict.reminders == 0
    assert verdict.source == "jev"


# ---- 5. PendingIntent ------------------------------------------------------------------------


async def test_pending_intent_fast_task_and_settles_once():
    fallback = intent.TurnIntent(requested=(), reminders=0, source="regex")
    calls = 0

    async def ask():
        nonlocal calls
        calls += 1
        return {k: _choice("one" if k == "reminder" else "no", probabilities={"no": 0.05 if k == "reminder" else 0.95}) for k in intent.QUESTIONS}

    task = asyncio.create_task(ask())
    await task
    pending = intent.PendingIntent(fallback, task)
    assert pending.reusable
    first = await pending()
    second = await pending()
    assert first is second
    assert first.reminders == 1 and first.source == "jev"
    assert calls == 1


async def test_pending_intent_waits_inside_budget(monkeypatch):
    monkeypatch.setattr(intent, "INTENT_WAIT", 0.5)
    fallback = intent.TurnIntent(requested=(), reminders=0, source="regex")
    gate = asyncio.Event()

    async def ask():
        await gate.wait()
        return {k: _choice("one" if k == "reminder" else "no", probabilities={"no": 0.05 if k == "reminder" else 0.95}) for k in intent.QUESTIONS}

    task = asyncio.create_task(ask())
    pending = intent.PendingIntent(fallback, task)

    async def release():
        await asyncio.sleep(0.02)
        gate.set()

    releaser = asyncio.create_task(release())
    verdict = await pending()
    await releaser
    assert verdict.reminders == 1
    assert verdict.source == "jev"


async def test_pending_intent_timeout_uses_regex_and_cancels_task(monkeypatch):
    monkeypatch.setattr(intent, "INTENT_WAIT", 0.05)
    fallback = intent.TurnIntent(requested=(), reminders=0, source="regex")
    never = asyncio.Event()

    async def ask():
        await never.wait()
        return {}

    task = asyncio.create_task(ask())
    pending = intent.PendingIntent(fallback, task)
    verdict = await pending()
    assert verdict == fallback
    assert verdict.source == "regex"
    assert task.cancelled()
    assert pending.reusable  # settled verdict remains cached and reusable


async def test_pending_intent_already_cancelled_task_returns_regex_without_error():
    fallback = intent.TurnIntent(requested=(), reminders=0, source="regex")

    async def ask():
        await asyncio.Event().wait()
        return {}

    task = asyncio.create_task(ask())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    pending = intent.PendingIntent(fallback, task)
    assert not pending.reusable
    verdict = await pending()
    assert verdict == fallback


# ---- Live eval script offline check ----------------------------------------------------------


async def test_eval_intent_script_offline_with_scripted_jev():
    import sys

    spec = importlib.util.spec_from_file_location("eval_intent", ROOT / "scripts/eval_intent.py")
    eval_intent = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = eval_intent
    spec.loader.exec_module(eval_intent)

    cases = eval_intent.parse_cases((ROOT / "tests/fixtures/intent_eval/cases.jsonl").read_text(encoding="utf-8"))
    assert len(cases) >= 55

    # Map rendered state back to expected case answers via MockTransport.
    expected_by_state = {eval_intent.case_state(case): case for case in cases}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        case = expected_by_state[body["state"]]
        answers = {}
        for kind in eval_intent.KINDS:
            if kind == "reminder":
                choice = {0: "no", 1: "one", 2: "several"}[case.reminders]
                probs = {"no": 0.96, "one": 0.03, "several": 0.01} if case.reminders == 0 else (
                    {"no": 0.02, "one": 0.93, "several": 0.05} if case.reminders == 1
                    else {"no": 0.02, "one": 0.08, "several": 0.90}
                )
            else:
                choice = "yes" if case.expect[kind] else "no"
                probs = {"yes": 0.95, "no": 0.05} if case.expect[kind] else {"yes": 0.04, "no": 0.96}
            answers[kind] = {"type": "choice", "choice": choice, "confidence": 0.95, "probabilities": probs}
        return httpx.Response(200, json={"answers": answers, "usage": {"cost": 0.00002}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        exit_code = await eval_intent.evaluate(cases, "test-key", "~typesafe/jev-latest", http=http)
    assert exit_code == 0


def test_a_partial_state_never_lets_jevs_no_drop_a_regex_hit():
    """Review of #185: Jev sees at most NEW_MSG_CHARS per message and NEW_BLOCK_CHARS per burst; a confident "no" on that
    cut state must not overrule a reminder the regex finds in the full text."""
    no = {kind: {"type": "choice", "choice": "no", "confidence": 0.99} for kind in intent.QUESTIONS}
    long_one = [UnreadText("x" * 520 + "\nremind me to call mum at 9pm", True, 1)]
    burst = [UnreadText("remind me to call mum at 9pm", True, 1)] + [UnreadText("y" * 450, True, i) for i in range(2, 7)]
    for unread in (long_one, burst):
        fallback = intent.regex_intent(unread, None, True)
        assert fallback.reminders == 1
        assert intent.partial(unread)
        verdict = intent.merge(no, fallback, partial=True)
        assert verdict.reminders == 1 and any(action.kind == "reminder" for action in verdict.requested)
    whole = [UnreadText("thanks!", True, 1)]
    assert not intent.partial(whole)
    assert intent.merge(no, intent.regex_intent(whole, None, True)).reminders == 0


@pytest.mark.parametrize("text, expected", [
    ("Search for that code in our chat", "history"),
    ("Please plan the entire trip with me", "planning"),
    ("I can plan the whole thing with me and Jo", None),
])
def test_support_fallback_is_only_for_direct_owner_requests(text, expected):
    own = [UnreadText(text, True)]
    assert intent.regex_intent(own, None, False).support == expected
    assert intent.regex_intent([UnreadText(text, False)], None, False).support is None
    if expected == "history":
        assert intent.required_lookup(own, {"search", "web_search"}) is None


@pytest.mark.parametrize("text, cue", [
    ("Message Flat 4B: parcel pickup is at 11am.", "message_chat"),
    ("Could you text Juniper: the rota is ready", "message_chat"),
    ("Message in Flat 4B: parcel pickup is at 11am.", ""),
    ("Message from Juniper: the rota is ready", ""),
    ("Message Flat 4B: actually wait", ""),
    ("Message Flat 4B: never mind", ""),
    ("Message Flat 4B and Juniper: parcel pickup at 11am", ""),
    ("Message Flat 4B: pickup at 11am. Set a reminder too.", ""),
    ("Please plan our entire move with me", "task_mode"),
    ("Can you plan the whole trip with me this afternoon?", "task_mode"),
    ("Make a shared mileage tracker with rows for driver and distance", "page_capabilities"),
    ("Build an expense tracker for the choir group, each row has an amount", "page_capabilities"),
    ("Make a shared expenses spreadsheet", ""),
    ("Create a shared mileage tracker as an Excel file", ""),
    ("Make me a tracker for my expenses", ""),
    ("Do we already have a tracker for the choir group?", ""),
    ("I don't want you to make a group tracker", ""),
    ("Make a group tracker without a page", ""),
])
def test_an_owner_work_hint_depends_on_a_direct_request_and_available_tools(text, cue):
    tools = {"task_mode", "page_capabilities", "draft_plugin", "message_chat"}
    owner = [UnreadText(text, True)]
    hint = intent.work_note(owner, tools, active=False)
    assert bool(hint) == bool(cue) and cue in hint
    assert not intent.work_note([UnreadText(text, False)], tools, active=False)
    assert not intent.work_note(owner + [UnreadText("actually wait", True)], tools, active=False)
    assert not intent.work_note(owner, set(), active=False)
    if cue == "message_chat":
        assert not intent.work_note([UnreadText(text, True, reply_to=2)], tools, active=False)
        assert not intent.work_note([UnreadText(text, True, media_kind="photo")], tools, active=False)
        assert text not in hint
    if cue == "task_mode":
        assert not intent.work_note(owner, tools, active=True)
    if cue == "page_capabilities":
        assert not intent.work_note(owner, {"draft_plugin"}, active=False)


@pytest.mark.parametrize("words, single", [
    ("Could you build a shared ledger for lunches: each row has a date, a payer and an amount.", True),
    ("Make a mileage tracker for the choir group with odometer readings and a total", True),
    ("Make a group expense tracker as well as a packing list.", False),
    ("Make a group expense tracker alongside a trip summary.", False),
    ("Create a shared ledger as well as a seating plan.", False),
    ("Build a shared ledger together with a map.", False),
    ("Make a shared ledger along with a dashboard.", False),
    ("Make a dashboard alongside a shared ledger with date and item.", False),
    ("Build a shared ledger for our next class trip.", True),
    ("Build one shared expense tracker and one mileage tracker.", False),
    ("Make a shared logbook and a dashboard for the class.", False),
    ("Build a shared ledger then make a separate timer.", False),
    ("Make a tracker for each group", False),
    ("Make a shared expense tracker for our trip group. Write me a one-page trip summary.", False),
    ("Create a tracker for the group and use your desktop to find flights to Osaka", False),
    ("Build a shared expense tracker and a packing list for the group", False),
    ("Build a shared expense tracker and a mileage log for the group", False),
    ("Make a shared expense tracker for the group: payer, amount, and look up flights to Osaka", False),
    ("Make a shared expense tracker for the group with payer and amount and a packing checklist", False),
    ("Create a shared ledger with date, member and total and a guide to using it", False),
    ("Make a shared ledger with payer, item and amount in dollars and a total", True),
    ("Make a shared ledger with date, member, cost and a dashboard", False),
    ("Build a tracker for the group with item, amount and a chart", False),
    ("Make a tracker for my hikes", False),
    ("Create a shared ledger as a spreadsheet", False),
])
def test_only_a_single_shared_tracker_closes_the_build_tools(words, single):
    assert intent.single_shared_tracker(words) is single


@pytest.mark.parametrize(("words", "minutes"), [
    ("Tell the group I'm running 10 minutes late", "10"),
    ("Please let Juniper know that I'll be 22 mins behind.", "22"),
    ("Message Flat 4B: I’m 6 min late!", "6"),
    ("Tell the team I'm 10 min late because of the bus.", None),
    ("Tell the team I'm 10 min late and they can go ahead.", None),
    ("Tell them not to say I'm 10 minutes late.", None),
    ("Tell me if I'm 10 min late.", None),
    ("She said to tell the group I'm 10 min late", None),
])
def test_only_a_plain_delay_has_one_duration_to_relay(words, minutes):
    assert intent.delay_minutes(words) == minutes


@pytest.mark.parametrize("earlier, limited", [
    ("My train is delayed.", True),
    ("Also ask Lee if they need a ride", False),
    ("Tell my sister too", False),
    ("Start without me", False),
    ("I need an answer by noon", False),
    ("Don't send it yet", False),
    ("Wait", False),
])
def test_a_delay_after_a_separate_instruction_keeps_the_ordinary_message_tool(earlier, limited):
    assert intent.single_chat_request((earlier, "Tell the team I'm 15 min late.")) is limited
    assert not intent.single_chat_request((earlier, "Tell the team about our meeting."))


@pytest.mark.parametrize("words, single", [
    ("Tell the group I'm running 10 minutes late", True),
    ("Please text Juniper: I'm on my way.", True),
    ("Let the club know we're here.", True),
    ("Ask Sora if she can arrive by 3pm today.", True),
    ("Send a note to the team about tomorrow.", True),
    ("Tell Sora and Juniper I'm on my way", False),
    ("Tell @Sora @Milo the time", False),
    ("Message both groups separately.", False),
    ("Tell Sora twice", False),
    ("Ask Milo on Saturday. Tell him the time too.", False),
    ("Tell Sora: I'm late. Remind me to call her at 4", False),
    ("Text Juniper plus the hikers", False),
    ("Send two notes to the team", False),
    ("Tell me when to message the club", False),
    ("She said to tell Sora the time", False),
])
def test_only_a_standalone_message_retires_the_chat_tool(words, single):
    assert intent.single_chat_message(words) is single


@pytest.mark.parametrize("words, single", [
    ("Plan the entire weekend with me", True),
    ("Could you plan the whole trip with me this afternoon: route, food and costs?", True),
    ("Plan the whole break with me and book the tickets", False),
    ("Plan the whole trip with me: itinerary, then invite the group", False),
    ("Plan the whole trip with me. Remind me to pack.", False),
    ("Plan the whole trip with me: create an itinerary and a packing list", False),
    ("Plan the whole trip with me: check my calendar", False),
    ("Plan the whole trip with me: read my cruise emails and look up transfers", False),
    ("Plan the entire holiday with me: check the files from the hotel", False),
    ("I wonder if you can plan the entire weekend with me", False),
])
def test_only_planning_by_itself_limits_the_turn(words, single):
    assert intent.single_plan(words) is single


def test_unsure_or_truncated_support_cannot_invent_planning_work():
    fallback = intent.TurnIntent((), 0, "regex")
    assert intent.merge({"support": _choice("planning", confidence=.7)}, fallback).support is None
    assert intent.merge({"support": _choice("planning")}, fallback, partial=True).support is None
    assert intent.merge({"support": _choice("planning")}, fallback).support == "planning"
    direct = intent.regex_intent([UnreadText("please plan the whole day with me", True)], None, False)
    assert intent.merge({"support": _choice("neither")}, direct).support is None


@pytest.mark.parametrize("text, delivery", [
    ("What did we do on Sunday, remind me, I forgot", False),
    ("When was our train again? Remind me.", False),
    ("What did we have for lunch yesterday remind me", False),
    ("When did you remind me to pack?", True),
    ("Did you already ping me?", True),
    ("Did the train reminder go off?", True),
    ("Has the reminder for 8 been delivered?", True),
    ("What did we do today, and did you remind me?", True),
])
def test_only_delivery_questions_require_reminder_history(text, delivery):
    lookup = intent.required_lookup([UnreadText(text, True)], {"remind"})
    assert (lookup is not None) == delivery
