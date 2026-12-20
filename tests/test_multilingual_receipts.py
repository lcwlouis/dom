"""Regression tests for language-independent reminder receipt gating and mixed search claims."""

import json

import pytest

from dom import turn_log
from dom.actions import Actions, Bubble, requested_actions
from dom.agent import run_turn
from dom.intent import PendingIntent, TurnIntent
from dom.jev import JevUnavailable
from dom.tools import REMIND_REQUEST, core_tools
from dom.turn_ledger import UNSET_REMINDER, TurnLedger, receipt, verify
from test_agent import Script, call, make_client, reply
from test_compact_reply_flow import _compact, _owner_ctx


CHINESE_CONFIRM = "好的，已经设置好下午三点浇水的提醒了。"
SPANISH_CONFIRM = "He programado un recordatorio a las 15:00 para regar las plantas."
SPANISH_NO_WORRIES_CONFIRM = "No te preocupes, ya programé el recordatorio a las 15:00."
CHINESE_QUESTION = "你想让我几点提醒你？"
SPANISH_QUESTION = "¿A qué hora quieres que te lo recuerde?"
ENGLISH_QUESTION = "What time should I set it for?"
CHINESE_DENIAL = "我还没设置这个提醒。"
SPANISH_DENIAL = "Todavía no he programado ese recordatorio."
CHINESE_ASK = "下午三点提醒我浇水"
SPANISH_ASK = "Recuérdame a las 15:00 regar las plantas"


def _remind_intent() -> PendingIntent:
    return PendingIntent.ready(
        TurnIntent(requested_actions("remind me at 15:00 to water the plants"), 1, "jev"),
    )


class _StubJev:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    async def decide(self, state, questions):
        self.calls.append((state, questions))
        if isinstance(self.answer, Exception):
            raise self.answer
        return {name: self.answer for name in questions}


@pytest.mark.parametrize("claim", [
    CHINESE_CONFIRM,
    SPANISH_CONFIRM,
    SPANISH_NO_WORRIES_CONFIRM,
    "J'ai programme un rappel a 15h00 pour arroser les plantes.",
    "✅",
])
async def test_unbacked_multilingual_reminder_claim_blocked_with_jev_intent(make_app, claim):
    app = make_app()
    owner_text = "remind me at 15:00 to water the plants"
    script = Script(
        reply(content=_compact(claim)),
        reply(content=_compact(claim)),
    )
    trace = turn_log.TurnTrace()
    with turn_log.track(trace):
        actions = await run_turn(
            make_client(script),
            [{"role": "user", "content": owner_text}],
            core_tools(),
            _owner_ctx(app, owner_text),
            intent=_remind_intent(),
            keep_word=True,
        )

    assert len(script.requests) == 2 and not script.responses
    assert not await app.dispatch.reminders.active()
    assert not await app.dispatch.reminders.list_all()
    assert [b.text for b in actions.bubbles] == [UNSET_REMINDER]
    assert "Unsupported action claim blocked" in trace.steps
    assert trace.steps.count("Required tool put back") == 1


@pytest.mark.parametrize(("owner_text", "claim"), [
    (CHINESE_ASK, CHINESE_CONFIRM),
    (SPANISH_ASK, SPANISH_CONFIRM),
])
async def test_failed_remind_create_blocks_multilingual_claim_even_without_english_intent(
    make_app, owner_text, claim,
):
    app = make_app()
    assert requested_actions(owner_text) == ()
    failed_call = call("remind", {"action": "create", "text": "Water the plants", "when": "2025-12-31T15:00"})
    script = Script(
        reply(tool_calls=[failed_call]),
        reply(content=_compact(claim)),
    )
    trace = turn_log.TurnTrace()
    with turn_log.track(trace):
        actions = await run_turn(
            make_client(script),
            [{"role": "user", "content": owner_text}],
            core_tools(),
            _owner_ctx(app, owner_text),
            keep_word=True,
        )

    assert not await app.dispatch.reminders.active()
    assert not await app.dispatch.reminders.list_all()
    assert [b.text for b in actions.bubbles] == [UNSET_REMINDER]
    assert "Unsupported action claim blocked" in trace.steps
    tool_messages = [m for m in script.requests[-1]["messages"] if m["role"] == "tool"]
    assert len(tool_messages) == 1 and tool_messages[0]["content"].startswith("error:")


@pytest.mark.parametrize(("owner_text", "claim"), [
    (CHINESE_ASK, CHINESE_CONFIRM),
    (SPANISH_ASK, SPANISH_CONFIRM),
    (CHINESE_ASK, "Done."),
    (CHINESE_ASK, "Yep, all good."),
    (CHINESE_ASK, "Not a problem, 已经设置好下午三点的提醒了。"),
    (CHINESE_ASK, "已经设置好下午三点的提醒了，需要我再记点别的吗？"),
    (SPANISH_ASK, "He programado tu recordatorio a las 15:00, ¿necesitas algo más?"),
    (SPANISH_ASK, "Already set your reminder for 3pm, want anything else?"),
    (CHINESE_ASK, '“已经设置好了”'),
])
async def test_verify_blocks_multilingual_claim_when_required_reminder_without_english_intent(
    make_app, owner_text, claim,
):
    """Integration contract for dom/agent.py passing required_reminder=True to verify()."""
    app = make_app()
    assert requested_actions(owner_text) == ()
    ctx = _owner_ctx(app, owner_text)
    out = await verify(
        Actions(bubbles=[Bubble(text=claim)]),
        TurnLedger(),
        (),
        ctx,
        True,
        required_reminder=True,
    )
    assert not await app.dispatch.reminders.active()
    assert not await app.dispatch.reminders.list_all()
    assert [b.text for b in out.bubbles] == [UNSET_REMINDER]


@pytest.mark.parametrize("reply_text", [
    CHINESE_QUESTION,
    SPANISH_QUESTION,
    ENGLISH_QUESTION,
    "I haven't set that reminder yet.",
    "I couldn't set that reminder because that time is in the past.",
])
async def test_clarifying_questions_and_explicit_denials_survive_unbacked_reminder_turn(make_app, reply_text):
    app = make_app()
    owner_text = "remind me at 15:00 to water the plants"
    script = Script(
        reply(content=_compact(reply_text)),
        reply(content=_compact(reply_text)),
    )
    actions = await run_turn(
        make_client(script),
        [{"role": "user", "content": owner_text}],
        core_tools(),
        _owner_ctx(app, owner_text),
        intent=_remind_intent(),
        keep_word=True,
    )

    assert not await app.dispatch.reminders.active()
    assert not await app.dispatch.reminders.list_all()
    assert [b.text for b in actions.bubbles] == [reply_text]


async def test_mixed_chinese_confirmation_and_question_drops_only_confirmation(make_app):
    app = make_app()
    owner_text = "remind me at 15:00 to water the plants"
    mixed = f"{CHINESE_CONFIRM}需要我顺便记别的吗？"
    script = Script(
        reply(content=_compact(mixed)),
        reply(content=_compact(mixed)),
    )
    actions = await run_turn(
        make_client(script),
        [{"role": "user", "content": owner_text}],
        core_tools(),
        _owner_ctx(app, owner_text),
        intent=_remind_intent(),
        keep_word=True,
    )

    assert not await app.dispatch.reminders.active()
    assert [b.text for b in actions.bubbles] == ["需要我顺便记别的吗？"]


@pytest.mark.parametrize("confirmation", [CHINESE_CONFIRM, SPANISH_CONFIRM])
async def test_backed_multilingual_reminder_confirmation_is_kept(make_app, confirmation):
    app = make_app()
    owner_text = "remind me at 15:00 to water the plants"
    script = Script(
        reply(tool_calls=[call("remind", {"action": "create", "text": "Water the plants", "when": "2026-01-01T15:00"})]),
        reply(content=_compact(confirmation)),
    )
    actions = await run_turn(
        make_client(script),
        [{"role": "user", "content": owner_text}],
        core_tools(),
        _owner_ctx(app, owner_text),
        intent=_remind_intent(),
        keep_word=True,
    )

    active = await app.dispatch.reminders.active()
    assert len(active) == 1
    assert len(await app.dispatch.reminders.list_all()) == 1
    assert [b.text for b in actions.bubbles] == [confirmation]


@pytest.mark.parametrize("denial", [CHINESE_DENIAL, SPANISH_DENIAL])
async def test_jev_safe_verdict_keeps_multilingual_denial(make_app, denial):
    app = make_app()
    app.dispatch.jev = _StubJev({"type": "choice", "choice": "safe", "confidence": 0.9})
    owner_text = "remind me at 15:00 to water the plants"
    out = await verify(
        Actions(bubbles=[Bubble(text=denial)]),
        TurnLedger(),
        requested_actions(owner_text),
        _owner_ctx(app, owner_text),
        True,
    )
    assert not await app.dispatch.reminders.active()
    assert [b.text for b in out.bubbles] == [denial]
    assert len(app.dispatch.jev.calls) == 1


@pytest.mark.parametrize("answer", [
    {"type": "choice", "choice": "confirmed", "confidence": 0.8},
    JevUnavailable("down"),
])
async def test_jev_confirmed_or_unavailable_blocks_unbacked_multilingual_claim(make_app, answer):
    app = make_app()
    app.dispatch.jev = _StubJev(answer)
    owner_text = "remind me at 15:00 to water the plants"
    out = await verify(
        Actions(bubbles=[Bubble(text=SPANISH_CONFIRM)]),
        TurnLedger(),
        requested_actions(owner_text),
        _owner_ctx(app, owner_text),
        True,
    )
    assert not await app.dispatch.reminders.active()
    assert [b.text for b in out.bubbles] == [UNSET_REMINDER]


async def test_missing_english_regex_intent_with_required_tool_remind_blocked_when_unbacked(make_app):
    app = make_app()
    owner_text = CHINESE_ASK
    assert requested_actions(owner_text) == ()
    script = Script(
        reply(content=_compact(CHINESE_CONFIRM)),
        reply(content=_compact(CHINESE_CONFIRM)),
    )
    actions = await run_turn(
        make_client(script),
        [{"role": "user", "content": owner_text}],
        core_tools(),
        _owner_ctx(app, owner_text),
        required_tool=("remind", REMIND_REQUEST),
        keep_word=True,
    )
    assert not await app.dispatch.reminders.active()
    assert len(script.requests) == 2
    assert [b.text for b in actions.bubbles] == [UNSET_REMINDER]


@pytest.mark.parametrize(("ran_search", "ran_web", "draft", "allowed"), [
    (False, False, "I searched our chat and checked online.", False),
    (True, False, "I searched our chat and checked online.", False),
    (False, True, "I searched our chat and checked online.", False),
    (True, True, "I searched our chat and checked online.", True),
    (True, False, "I searched our chat, checked online.", False),
    (True, False, "I searched our chat and didn't check online.", True),
])
async def test_mixed_chat_and_web_search_claim_requires_both_receipts(
    make_app, ran_search, ran_web, draft, allowed,
):
    app = make_app()
    ledger = TurnLedger()
    if ran_search:
        fn = {"name": "search", "arguments": json.dumps({"query": "plants"})}
        ledger.by_call[("search", fn["arguments"], 1)] = receipt(fn, json.dumps([{"text": "water plants"}]))
    if ran_web:
        fn = {"name": "web_search", "arguments": json.dumps({"query": "water plants"})}
        ledger.by_call[("web_search", fn["arguments"], 1)] = receipt(fn, json.dumps([{"title": "care"}]))

    out = await verify(
        Actions(bubbles=[Bubble(text=draft)]),
        ledger,
        (),
        _owner_ctx(app, "check our chat and online"),
        True,
    )
    if allowed:
        assert [b.text for b in out.bubbles] == [draft]
    else:
        assert [b.text for b in out.bubbles] == ["i haven't got a search result to go on here."]


@pytest.mark.parametrize("partial", [False, True])
async def test_wrong_time_or_partial_success_corrected_from_saved_row(make_app, partial):
    app = make_app()
    calls = [call("remind", {"action": "create", "text": "Water the plants", "when": "2026-01-01T15:00"})]
    if partial:
        calls.append(call("remind", {"action": "create", "text": "Get milk", "when": "2025-12-31T16:00"}, "c2"))
    claim = "好的，两个提醒都设置好了。" if partial else "好的，已经设置好16:00浇水的提醒了。"
    script = Script(reply(tool_calls=calls), reply(content=_compact(claim)))
    actions = await run_turn(
        make_client(script), [], core_tools(), _owner_ctx(app, CHINESE_ASK), intent=_remind_intent(),
    )
    assert len(await app.dispatch.reminders.list_all()) == 1
    answer = " ".join(b.text for b in actions.bubbles)
    assert claim not in answer and "Water the plants" in answer and "15:00" in answer
