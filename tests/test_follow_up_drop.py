"""Calling off one follow-up (F-7, built to #418's redesign): when the owner says "no need to check back about the
badminton", Dom drops exactly that follow-up and none of the others. His own words this turn decide, read by Jev, never
the model's say-so; a reply that says one was dropped needs the drop's receipt; and a drop survives a restart like any
confirmed change (dom.turn_effects). Jev is scripted; names and data are made up."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest

from dom.actions import REQUESTED_ACTIONS
from dom.agent import execute_tool_call, run_turn
from dom.telegram import handlers
from dom.tools import BETWEEN_CHATS, TurnCtx
from dom.cross_chat import DROPPED_BY_OWNER
from dom.turn_ledger import FOLLOW_UP_OPEN
from test_agent import Script, call, reply, said
from test_turn_effects import Model, owner_message, restart, sent_texts, told, use
from test_usage import chat, online
from tghelpers import OWNER, drain_dispatch

ALICE, BOB = 7001, 7002
BADMINTON = "ask how the badminton tournament went"
INTERVIEW = "ask how the job interview went"
CALL_OFF = "no need to check back about the badminton"


class Jev:
    """A scripted decisions model: `answers` by question key (a prefix ending in "_" answers every key it starts)."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls: list[tuple[str, dict]] = []

    async def decide(self, state, questions):
        self.calls.append((state, questions))
        out = {}
        for key in questions:
            out[key] = self.answers.get(key) or next(
                (answer for prefix, answer in self.answers.items() if prefix.endswith("_") and key.startswith(prefix)),
                None,
            )
        return out


def pick(choice: str, confidence: float = 0.9) -> dict:
    return {"type": "choice", "choice": choice, "confidence": confidence}


async def follow_up(app, sender: int, name: str, gist: str, msg_id: int, *, shadow: bool = False) -> int:
    await app.store.resolve_person(sender, name.lower(), name)
    at = app.dispatch.now()
    return await app.store.add_follow_up(-100500, at, {
        "source_scope": "group", "source_title": "Racket Club", "source_msg_id": msg_id, "said_by": sender,
        "gist": gist, "care": "plain", "target_chat_id": -100500, "due_at": at + timedelta(days=1), "why": "noted",
        "shadow": shadow, "expires_at": at + timedelta(days=7),
    })


async def two_open(app) -> tuple[int, int]:
    return await follow_up(app, ALICE, "Alice", BADMINTON, 11), await follow_up(app, BOB, "Bob", INTERVIEW, 12)


async def state_of(app, item_id: int) -> str:
    return (await app.store.mind_item(item_id))["state"]


def ctx(app, *texts: str, unread: bool = True, scope: str = "owner_dm") -> TurnCtx:
    return TurnCtx(scope, OWNER, OWNER, app.home, app.store, OWNER, app=app, reminders=app.dispatch.reminders,
                   owner_texts=texts, owner_texts_unread=unread)


async def run(args: dict, turn: TurnCtx) -> str:
    """The tool's answer as the model reads it (dom.agent.execute_tool_call): a refusal comes back as an error."""
    return await execute_tool_call({"id": "c1", "function": {"name": "between_chats", "arguments": json.dumps(args)}},
                                   {"between_chats": BETWEEN_CHATS}, turn)


async def drop(app, *texts: str, **args) -> str:
    return await run({"action": "drop", **args}, ctx(app, *texts))


# ---- the tool -------------------------------------------------------------------------------------------------------


async def test_calling_off_one_follow_up_drops_exactly_that_one(make_app):
    app = make_app()
    badminton, interview = await two_open(app)
    app.dispatch.jev = Jev(called_off=pick(f"f{badminton}"))
    result = await drop(app, CALL_OFF, description="the badminton")
    assert result == f'Dropped the follow-up "{BADMINTON}", so no checking back on it.'
    assert await state_of(app, badminton) == "dropped" and await state_of(app, interview) == "open"
    state, questions = app.dispatch.jev.calls[0]
    assert CALL_OFF in state
    criteria = questions["called_off"]["criteria"]
    assert "from Alice" in criteria[f"f{badminton}"] and "from Bob" in criteria[f"f{interview}"]  # person weighed too


@pytest.mark.parametrize("texts", [("summarize this note for me",), ("can you read me what Bob said?",)])
async def test_the_models_say_so_never_drops_one(make_app, texts):
    """A turn that only read a note closes nothing, whatever the model passes as the description."""
    app = make_app()
    badminton, interview = await two_open(app)
    app.dispatch.jev = Jev(called_off=pick("none"))
    result = await drop(app, *texts, description="the badminton")
    assert result.startswith("error: Not dropped")
    assert await state_of(app, badminton) == "open" and await state_of(app, interview) == "open"


async def test_no_owner_words_this_turn_drop_nothing_and_never_ask_jev(make_app):
    app = make_app()
    badminton, _ = await two_open(app)
    app.dispatch.jev = Jev(called_off=pick(f"f{badminton}"))
    result = await run({"action": "drop", "description": "badminton"},
                       TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, app=app))
    assert result.startswith("error: Not dropped: only the owner's own words")
    assert app.dispatch.jev.calls == [] and await state_of(app, badminton) == "open"


async def test_a_named_person_with_no_follow_up_of_theirs_drops_nothing(make_app):
    """"Carol's interview" with only Bob's open: Jev answers none, and the only interview stays open."""
    app = make_app()
    badminton, interview = await two_open(app)
    app.dispatch.jev = Jev(called_off=pick("none"))
    result = await drop(app, "no need to ask about Carol's interview")
    assert result.startswith("error: Not dropped") and f'#{interview} "{INTERVIEW}" (from Bob)' in result
    assert await state_of(app, interview) == "open" and await state_of(app, badminton) == "open"


@pytest.mark.parametrize(("answer", "args"), [
    (pick("unclear"), {}),  # a tie
    (pick("f{badminton}", confidence=0.5), {}),  # not sure enough
    (None, {}),  # no usable answer
    (pick("f{badminton}"), {"id": "{interview}"}),  # the number given isn't the one his words call off
])
async def test_a_tie_a_weak_answer_or_a_mismatch_drops_nothing(make_app, answer, args):
    app = make_app()
    badminton, interview = await two_open(app)
    ids = {"badminton": badminton, "interview": interview}
    if answer is not None:
        answer = {**answer, "choice": answer["choice"].format(**ids)}
    app.dispatch.jev = Jev(called_off=answer)
    result = await drop(app, CALL_OFF, **{key: value.format(**ids) for key, value in args.items()})
    assert result.startswith("error: Not dropped")
    assert await state_of(app, badminton) == "open" and await state_of(app, interview) == "open"


async def test_a_follow_up_closed_meanwhile_gives_no_receipt(make_app):
    app = make_app()
    badminton, _ = await two_open(app)
    app.dispatch.jev = Jev(called_off=pick(f"f{badminton}"))
    real = app.store.settle_follow_up

    async def closed_first(item_id, at, **kwargs):  # it was sent, say, a moment before
        await real(item_id, at, state="done", why="sent")
        return await real(item_id, at, **kwargs)

    app.store.settle_follow_up = closed_first
    result = await drop(app, CALL_OFF)
    assert result == "error: Not dropped: that follow-up closed meanwhile."


async def test_a_turn_going_back_to_an_answered_message_drops_nothing(make_app):
    """The owner_texts_unread gate: words Dom already answered are not this turn's say-so."""
    app = make_app()
    badminton, _ = await two_open(app)
    app.dispatch.jev = Jev(called_off=pick(f"f{badminton}"))
    result = await run({"action": "drop"}, ctx(app, CALL_OFF, unread=False))
    assert result.startswith("error: Not dropped: only the owner's own words")
    assert app.dispatch.jev.calls == [] and await state_of(app, badminton) == "open"


async def test_a_shadow_follow_up_is_never_offered_or_dropped(make_app):
    app = make_app()
    badminton, _ = await two_open(app)
    ghost = await follow_up(app, ALICE, "Alice", "ask how the badminton final went", 13, shadow=True)
    app.dispatch.jev = Jev(called_off=pick(f"f{badminton}"))
    await drop(app, CALL_OFF)
    [(state, questions)] = app.dispatch.jev.calls
    assert f"f{ghost}" not in questions["called_off"]["criteria"] and await state_of(app, ghost) == "open"


async def test_jev_reads_only_the_owners_words_never_the_models_description(make_app):
    app = make_app()
    badminton, _ = await two_open(app)
    app.dispatch.jev = Jev(called_off=pick(f"f{badminton}"))
    await drop(app, CALL_OFF, description="the interview, Dom thinks")
    [(state, _)] = app.dispatch.jev.calls
    assert json.loads(state) == {"owner": [CALL_OFF]}


# ---- the claim check ------------------------------------------------------------------------------------------------


RULE_ASKED = tuple(action for action in REQUESTED_ACTIONS if action.kind == "rule")  # Jev's intent answer


async def turn(app, owner_text: str, *replies, scope: str = "owner_dm") -> str:
    script = Script(*replies)
    async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as http:
        answer = await run_turn(chat(http, app), [{"role": "user", "content": owner_text}], [BETWEEN_CHATS],
                                ctx(app, owner_text, scope=scope), keep_word=True, requested=RULE_ASKED)
    return "\n".join(bubble.text for bubble in answer.bubbles)


@pytest.mark.parametrize("draft", ["It was already dropped.", "Yep, that one's already dropped."])
async def test_a_reply_saying_it_was_dropped_with_nothing_dropped_is_corrected(make_app, draft):
    app = make_app()
    badminton, _ = await two_open(app)
    app.dispatch.jev = Jev(said_=pick("dropped"))
    sent = await turn(app, CALL_OFF, reply(said(draft)), reply(said(draft)))
    assert await state_of(app, badminton) == "open"
    assert sent == FOLLOW_UP_OPEN


async def test_control_a_reply_after_a_real_drop_is_left_alone(make_app):
    app = make_app()
    badminton, interview = await two_open(app)
    app.dispatch.jev = Jev(called_off=pick(f"f{badminton}"), said_=pick("dropped"))
    sent = await turn(app, CALL_OFF,
                      reply(tool_calls=[call("between_chats", {"action": "drop", "description": "the badminton"})]),
                      reply(said("dropped it, no more badminton questions.")))
    assert sent == "dropped it, no more badminton questions."
    assert await state_of(app, badminton) == "dropped" and await state_of(app, interview) == "open"


async def test_a_refused_drop_reported_as_done_is_corrected(make_app):
    app = make_app()
    badminton, interview = await two_open(app)
    app.dispatch.jev = Jev(called_off=pick("unclear"), said_0=pick("dropped"))  # "talk soon!" says nothing of it
    sent = await turn(app, CALL_OFF,
                      reply(tool_calls=[call("between_chats", {"action": "drop", "description": "the badminton"})]),
                      reply(said("dropped it. talk soon!")))
    assert await state_of(app, badminton) == "open" and await state_of(app, interview) == "open"
    assert sent == f"{FOLLOW_UP_OPEN} talk soon!"


async def test_a_saved_rule_about_check_ins_is_not_corrected_as_a_drop(make_app):
    """S3: after a rule add, Dom speaks of the rule; the drop claim check doesn't read the reply at all."""
    app = make_app()
    await two_open(app)
    app.dispatch.jev = Jev(said_=pick("dropped"))
    sent = await turn(app, "never check back on Alice's stuff",
                      reply(tool_calls=[call("between_chats", {"action": "add", "about": "follow_ups", "effect": "never",
                                                               "description": "Alice's things", "person": "Alice"})]),
                      reply(said("saved it: no more checking back on Alice's things.")))
    assert FOLLOW_UP_OPEN not in sent
    assert not any("said_0" in questions for _, questions in app.dispatch.jev.calls)
    criteria = __import__("dom.turn_ledger", fromlist=["_FOLLOW_UP_CLAIM"])._FOLLOW_UP_CLAIM["criteria"]
    assert "rule about check-ins from now on" in criteria["other"]


async def test_dropped_both_beside_a_refused_drop_is_corrected(make_app):
    """S9: one drop went through and one was refused, so "dropped both" says more than was done."""
    app = make_app()
    badminton, interview = await two_open(app)
    picks = iter([pick(f"f{badminton}"), pick("unclear")])

    async def jev_reads(words, open_ones, thread_id):
        choice = next(picks)["choice"]
        return "unclear" if choice == "unclear" else next(item for item in open_ones if f"f{item['id']}" == choice)

    app.dispatch.cross_chat._called_off = jev_reads
    app.dispatch.jev = Jev(said_0=pick("dropped"))
    sent = await turn(app, "no need to check back about the badminton or the interview",
                      reply(tool_calls=[call("between_chats", {"action": "drop"}, "a"),
                                        call("between_chats", {"action": "drop"}, "b")]),
                      reply(said("dropped both.")))
    assert await state_of(app, badminton) == "dropped" and await state_of(app, interview) == "open"
    assert FOLLOW_UP_OPEN in sent
    [(state, _)] = app.dispatch.jev.calls
    assert json.loads(state)["dropped"] == [BADMINTON]


async def test_control_naming_only_the_one_dropped_beside_a_refused_drop_stands(make_app):
    app = make_app()
    badminton, interview = await two_open(app)
    picks = iter([pick(f"f{badminton}"), pick("unclear")])

    async def jev_reads(words, open_ones, thread_id):
        choice = next(picks)["choice"]
        return "unclear" if choice == "unclear" else next(item for item in open_ones if f"f{item['id']}" == choice)

    app.dispatch.cross_chat._called_off = jev_reads
    app.dispatch.jev = Jev(said_0=pick("dropped_listed"))
    sent = await turn(app, "no need to check back about the badminton or the interview",
                      reply(tool_calls=[call("between_chats", {"action": "drop"}, "a"),
                                        call("between_chats", {"action": "drop"}, "b")]),
                      reply(said("dropped the badminton one.")))
    assert sent.startswith("dropped the badminton one.")


async def test_a_drop_made_last_turn_may_be_told_as_already_done(make_app):
    """S10: the badminton follow-up was called off a turn ago; "already dropped that one" is true."""
    app = make_app()
    badminton, _ = await two_open(app)
    await app.store.settle_follow_up(badminton, app.dispatch.now(), state="dropped", why="the owner said not to",
                                     drop_reason=DROPPED_BY_OWNER)
    app.dispatch.jev = Jev(called_off=pick("none"), said_=pick("dropped_listed"))
    sent = await turn(app, CALL_OFF,
                      reply(tool_calls=[call("between_chats", {"action": "drop", "description": "the badminton"})]),
                      reply(said("already dropped that one.")))
    assert sent == "already dropped that one."
    state = next(state for state, questions in app.dispatch.jev.calls if "said_0" in questions)
    assert json.loads(state)["dropped"] == [BADMINTON]


async def test_the_claim_check_reads_nothing_outside_the_owners_dm(make_app):
    app = make_app()
    await two_open(app)
    app.dispatch.jev = Jev(said_=pick("dropped"))
    sent = await turn(app, CALL_OFF, reply(said("It was already dropped.")), scope="group")
    assert sent == "It was already dropped."
    assert app.dispatch.jev.calls == []


# ---- a restart ------------------------------------------------------------------------------------------------------


async def test_a_drop_cut_off_before_the_reply_is_told_once_and_the_others_stay_open(make_app):
    app = make_app()
    await online(app, OWNER)
    badminton, interview = await two_open(app)
    cross = app.dispatch.cross_chat

    async def jev_reads(words, open_ones, thread_id):  # Jev's pick, without a Jev on the whole dispatch
        return next(item for item in open_ones if item["id"] == badminton)

    cross._called_off = jev_reads
    model = Model(reply(tool_calls=[call("between_chats", {"action": "drop", "description": "the badminton"})]), hold_at=2)
    use(app, model)
    await handlers.handle_message(app, owner_message(app, 1, CALL_OFF))
    await asyncio.wait_for(model.reached.wait(), timeout=5)
    await app.dispatch.close()
    assert await state_of(app, badminton) == "dropped" and sent_texts(app) == []

    after = Model(reply(tool_calls=[call("between_chats", {"action": "drop", "description": "the badminton"})]),
                  reply(said("dropped!")))
    restart(app, after, minutes=1)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert after.requests == []
    assert sent_texts(app) == told(f'dropped the follow-up "{BADMINTON}", so no checking back on it.')
    assert await state_of(app, interview) == "open"  # the other one, untouched
    assert await app.store.turn_effects(OWNER) == []


async def test_a_drop_stopped_mid_call_is_read_from_the_follow_ups(make_app):
    app = make_app()
    await online(app, OWNER)
    badminton, interview = await two_open(app)
    cross, reached = app.dispatch.cross_chat, asyncio.Event()

    async def jev_reads(words, open_ones, thread_id):
        return next(item for item in open_ones if item["id"] == badminton)

    real = app.store.settle_follow_up

    async def settles_then_stops(*args, **kwargs):
        await real(*args, **kwargs)
        reached.set()
        await asyncio.Future()

    cross._called_off = jev_reads
    app.store.settle_follow_up = settles_then_stops
    use(app, Model(reply(tool_calls=[call("between_chats", {"action": "drop", "description": "the badminton"})])))
    await handlers.handle_message(app, owner_message(app, 1, CALL_OFF))
    await asyncio.wait_for(reached.wait(), timeout=5)
    await app.dispatch.close()
    app.store.settle_follow_up = real

    after = Model(reply(said("dropped!")))
    restart(app, after, minutes=1)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert after.requests == []
    assert sent_texts(app) == told(f'dropped the follow-up "{BADMINTON}", so no checking back on it.')
    assert await state_of(app, interview) == "open"
    assert (await app.store.mind_item(badminton))["drop_reason"] == DROPPED_BY_OWNER  # the owner's, not a lapse


async def test_a_drop_stopped_while_choosing_is_never_credited_with_another_drop(make_app):
    """R2: the drop stops while Jev is choosing; the owner then drops the interview himself. Nothing was bound to the
    turn, so the interview's drop is not told as its doing: the turn runs again and drops the badminton."""
    app = make_app()
    await online(app, OWNER)
    badminton, interview = await two_open(app)
    cross, reached = app.dispatch.cross_chat, asyncio.Event()

    async def jev_stops(words, open_ones, thread_id):
        reached.set()
        await asyncio.Future()

    cross._called_off = jev_stops
    use(app, Model(reply(tool_calls=[call("between_chats", {"action": "drop", "description": "the badminton"})])))
    await handlers.handle_message(app, owner_message(app, 1, CALL_OFF))
    await asyncio.wait_for(reached.wait(), timeout=5)
    await app.dispatch.close()
    await app.store.settle_follow_up(interview, app.dispatch.now(), state="dropped", why="the owner said not to",
                                     drop_reason=DROPPED_BY_OWNER)

    async def jev_reads(words, open_ones, thread_id):
        return next(item for item in open_ones if item["id"] == badminton)

    after = Model(reply(tool_calls=[call("between_chats", {"action": "drop", "description": "the badminton"})]),
                  reply(said("dropped the badminton one!")))
    restart(app, after, minutes=1)
    app.dispatch.cross_chat._called_off = jev_reads
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert sent_texts(app) == ["dropped the badminton one!"]
    assert INTERVIEW not in "".join(sent_texts(app))
    assert await state_of(app, badminton) == "dropped"


async def test_a_number_refers_to_the_list_delivered_to_the_owner(make_app, monkeypatch):
    app = make_app()
    await online(app, OWNER)
    first, second = await two_open(app)
    cross = app.dispatch.cross_chat
    original = cross._open_follow_ups
    first_list = {item["id"]: item for item in await original()}

    async def ordered():
        return [first_list[first], first_list[second]]

    monkeypatch.setattr(cross, "_open_follow_ups", ordered)
    shown = await run({"action": "list"}, ctx(app, "what follow-ups are waiting?"))
    from dom.actions import Actions, Bubble
    from dom.telegram import executor

    await executor.perform(app.bot, app.store, OWNER, 1, Actions(bubbles=[Bubble(text=shown)]),
                           sleep=app.sleep, now=app.dispatch.now)
    assert f"2. #{second}" in sent_texts(app)[0]

    async def reordered():
        return [first_list[second], first_list[first]]

    monkeypatch.setattr(cross, "_open_follow_ups", reordered)
    app.dispatch.jev = Jev(called_off=pick("ordinal_2"))
    assert "Dropped the follow-up" in await drop(app, "drop the 2nd one")
    assert await state_of(app, first) == "open"
    assert await state_of(app, second) == "dropped"


async def test_a_rule_and_follow_up_drop_are_both_reported_after_restart(make_app):
    app = make_app()
    await online(app, OWNER)
    badminton, interview = await two_open(app)
    app.dispatch.jev = Jev(called_off=pick(f"f{badminton}"))
    model = Model(reply(tool_calls=[
        call("between_chats", {"action": "add", "about": "pings", "effect": "never", "description": "badminton"}),
        call("between_chats", {"action": "drop", "id": str(badminton)}, call_id="drop"),
    ]), hold_at=2)
    use(app, model)
    await handlers.handle_message(app, owner_message(app, 1, "don't ping me about badminton, and " + CALL_OFF))
    await asyncio.wait_for(model.reached.wait(), timeout=5)
    await app.dispatch.close()
    assert len(await app.store.turn_effects(OWNER)) == 2
    after = Model()
    restart(app, after, minutes=1)
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    assert sent_texts(app) == told('saved rule #1: pings and answers, anywhere: never: "badminton".',
                                   f'dropped the follow-up "{BADMINTON}", so no checking back on it.')
    assert await state_of(app, badminton) == "dropped" and await state_of(app, interview) == "open"
    assert len(await app.store.mind_rules(revoked=True)) == 1
    assert await app.store.turn_effects(OWNER) == [] and after.requests == []


async def test_ordinal_drop_uses_only_the_speaking_thread(make_app):
    from dom.actions import Actions, Bubble
    from dom.telegram import executor

    app = make_app()
    await online(app, OWNER)
    first, second = await two_open(app)
    for thread, item in [(None, first), (77, second)]:
        text = f"Follow-ups waiting:\n1. #{item} follow-up"
        await executor.perform(app.bot, app.store, OWNER, 1, Actions(bubbles=[Bubble(text=text)]),
                               thread_id=thread, sleep=app.sleep, now=app.dispatch.now)
    app.dispatch.jev = None
    from dataclasses import replace

    other = replace(ctx(app, "drop the first one"), thread_id=88)
    assert "Not dropped" in await run({"action": "drop"}, other)
    assert "Dropped" in await drop(app, "drop the first one")
    assert await state_of(app, first) == "dropped"
    assert await state_of(app, second) == "open"
