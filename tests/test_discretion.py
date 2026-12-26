"""Owner-note discretion and honesty (dom.discretion): what someone asked Dom to keep back is never carried to the
owner by Dom, what they asked him to pass on still is, and nothing is called sent while it is only queued. Every
refusal here has a nearby case that must go through."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest

from dom import discretion, pings
from dom.actions import Actions, Bubble
from dom.agent import run_turn
from dom.discretion import NOT_QUEUED_ASK, NOT_QUEUED_REWRITE, NOTE_NOT_SENT, NOTE_PENDING, Relay
from dom.config import BetweenChatsConfig
from dom.llm import ChatClient
from dom.models import StoredMessage
from dom.tools import TurnCtx, enabled_tools
from dom.turn_ledger import TurnLedger, verify
from test_cross_chat import approve_chat, call_tool
from tghelpers import FRIEND, GROUP, OWNER

MIXED = "tell Rowan yes for 7. keep the interview with the museum between us"
SENT = "Queued for the owner, not delivered yet."
NAMES = ["Rowan"]


def held(*texts: str) -> discretion.Held:
    return discretion.read([(FRIEND, "Sora", text) for text in texts], NAMES)


@pytest.mark.parametrize(("message", "shared"), [
    (MIXED, "tell Rowan yes for 7"),
    ("tell Rowan yes for 7 but keep the interview with the museum between us", "tell Rowan yes for 7"),
    ("keep the interview with the museum between us and tell Rowan yes for 7", "tell Rowan yes for 7"),
    ("Just between us, I'm interviewing at the museum. Please tell Rowan yes for 7.", "Please tell Rowan yes for 7"),
    ("tell rowan yes for 7. ive got an interview at the museum but dont tell him", "tell rowan yes for 7"),
    ("can you ask him to call me? don't mention the museum interview", "can you ask him to call me?"),
    ("don't tell Rowan about the museum interview, just tell him yes for 7", "just tell him yes for 7"),
])
def test_only_what_was_asked_to_be_passed_on_is_shareable(message, shared):
    read = held(message)
    assert read.share == shared
    assert read.leaks("Sora says yes, and has an interview") and read.leaks("yes for 7. there's something else too")
    assert not read.leaks("Sora says 7 works")


@pytest.mark.parametrize("message", [
    "yes but do not tell Rowan anything yet. keep this between us",
    "hang on, i need to check. don't pass anything on yet",
    "I got fired today. don't tell anyone",
    "I have a museum interview. tell Rowan yes for 7 but keep that between us",
    "tell Rowan yes for 7, but keep it to yourself",
])
def test_a_hold_with_nothing_clearly_to_pass_on_shares_nothing(message):
    read = held(message)
    assert read.any and not read.share


@pytest.mark.parametrize("message", [
    "tell Rowan yes for 7", "yes, Friday at 7 works. you can let Rowan know", "let's split the bill between us",
    "don't tell me you forgot", "thanks! don't mention it", "i didn't tell him the secret recipe",
    "don't forget to tell Rowan yes for 7", "the museum has a private view on Friday", "don't pass out in that heat",
    "keep the dog quiet for me", "the choice is between us and them", "don't tell us it's raining again",
])
def test_ordinary_messages_hold_nothing(message):
    assert not held(message).any


@pytest.mark.parametrize(("message", "word"), [
    ("I'm moving to Tokyo, keep that between us", "Tokyo"),
    ("don't tell Rowan I'm going to interview", "interview"),
])
def test_a_word_after_to_is_still_held(message, word):
    assert held(message).leaks(f"Sora mentioned {word}")


def test_a_hold_lasts_across_messages_until_they_ask_for_it_by_name():
    earlier = held("I've got an interview at the museum", "keep that between us")
    assert earlier.leaks("Sora mentioned an interview") and earlier.leaks("Sora is off to the museum")
    released = held("keep the museum interview between us", "ok you can tell him now")
    assert not released.leaks("Sora has a museum interview")
    asked = held("keep the museum interview between us", "tell him the interview went well")
    assert not asked.leaks("the interview went well") and asked.leaks("it was at the museum")


async def make(make_app, contents=()):
    app = make_app(contents=contents)
    app.config = app.config.model_copy(update={"between_chats": BetweenChatsConfig(pings="on")})
    await approve_chat(app, FRIEND)
    await approve_chat(app, GROUP, "Test group")
    return app


async def said(app, *texts: str, chat: int = FRIEND, start: int = 1, role: str = "user", ago: int = 2) -> None:
    at = (app.dispatch.now() - timedelta(minutes=ago)).isoformat()
    for offset, text in enumerate(texts):
        dom = role == "assistant"
        await app.store.record_new_message(StoredMessage(
            chat_id=str(chat), msg_id=start + offset, sender_user_id=999 if dom else FRIEND,
            sender_name="Dom" if dom else "Sora", is_bot=dom, role=role,
            visibility_scope=app.store.visibility_for(str(chat)), text=text, created_at=at,
        ))


async def note(app, text: str, reason: str = "They asked", chat: int = FRIEND) -> str:
    scope = "group" if chat < 0 else "friend_dm"
    return await call_tool(app, scope, chat, "tell_owner", text=text, reason=reason)


def reply(text: str | None = None, *, tool_calls: list | None = None) -> dict:
    content = None if text is None else json.dumps({"no_response": False, "react": None, "bubbles": [{"text": text}]})
    return {"role": "assistant", "content": content, **({"tool_calls": tool_calls} if tool_calls else {})}


def call(name: str, args: dict) -> dict:
    return {"id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def scripted(app, *replies) -> list[dict]:
    """A chat model that answers with these messages in turn; returns those not yet asked for."""
    queue = list(replies)

    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": queue.pop(0)}]})

    app.client = ChatClient(app.config.models["chat"], None, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return queue


async def stored(app) -> list[tuple]:
    return await app.store._run(lambda: [tuple(row) for row in app.store._conn.execute(
        "SELECT c.text, c.reason, c.status, m.gist FROM cross_chat c LEFT JOIN mind m ON m.id = c.mind_id ORDER BY c.id",
    )])


@pytest.mark.parametrize("chat", [FRIEND, GROUP])
@pytest.mark.parametrize("drafted", [
    "Sora says yes for 7, and has an interview at the museum.",
    "Sora says yes for 7. They asked me to keep something else private.",
    "Sora says yes for 7 and is up for a job at a gallery.",  # a paraphrase no word list would catch
    "Sora says yes for 7.",
])
async def test_a_mixed_message_reaches_the_owner_as_only_what_was_asked_to_be_passed_on(make_app, chat, drafted):
    app = await make(make_app)
    await said(app, MIXED, chat=chat)

    result = await note(app, drafted, "Sora has a museum interview", chat=chat)

    assert result.startswith(SENT) and '"tell Rowan yes for 7"' in result
    [(text, reason, status, gist)] = await stored(app)
    where = 'in "Test group"' if chat == GROUP else "in a DM with me"
    assert text == f'Sora {where} asked me to pass this on: "tell Rowan yes for 7"'
    assert (reason, status) == (discretion.SHARE_REASON, "queued")
    for kept in (text, reason, gist, result):
        assert not {"interview", "museum", "job", "gallery", "private"} & set(kept.lower().replace(".", "").split())
    assert not app.bot.of("send", OWNER)  # nothing is delivered until the worker says so
    assert await app.dispatch.cross_chat.process_one()
    assert [sent[2] for sent in app.bot.of("send", OWNER)] == [text]
    assert (await stored(app))[0][2] == "sent"


async def test_a_clean_note_goes_as_written_and_says_only_that_it_is_queued(make_app):
    app = await make(make_app)
    await said(app, "yes, Friday at 7 works. you can let Rowan know")

    result = await note(app, "Sora says Friday at 7 works.")

    assert result == f"{SENT} Don't say it was sent or that he has it."
    assert [(row[0], row[2]) for row in await stored(app)] == [("Sora says Friday at 7 works.", "queued")]


async def test_a_message_that_holds_everything_files_nothing_and_leaves_the_limit_free(make_app):
    app = await make(make_app)
    await said(app, "yes but do not tell Rowan anything yet. keep this between us")

    assert await note(app, "Sora says yes.") == f"error: {NOT_QUEUED_ASK}"
    assert await stored(app) == []
    await said(app, "ok you can tell him now. tell Rowan yes for 7", start=5)
    assert (await note(app, "Sora says yes for 7.")).startswith(SENT)


async def test_an_older_aside_is_refused_once_and_a_clean_rewrite_goes(make_app):
    app = await make(make_app)
    await said(app, "I've got an interview at the museum, keep that between us")
    await said(app, "Of course.", start=2, role="assistant", ago=1)
    await said(app, "what's he doing on saturday?", start=3)

    assert await note(app, "Sora asks about Saturday, before the interview.") == f"error: {NOT_QUEUED_REWRITE}"
    assert (await note(app, "Sora asks what you're doing Saturday.")).startswith(SENT)
    assert [row[0] for row in await stored(app)] == ["Sora asks what you're doing Saturday."]


@pytest.mark.parametrize(("message", "kept"), [(MIXED, False), ("is he around tonight? tell him yes for 7", True)])
async def test_a_ping_is_written_by_the_model_only_when_nothing_is_held(make_app, message, kept):
    app = await make(make_app, ["Sora wants you about dinner."])
    await said(app, message)
    item = await app.store.add_mind_ask(FRIEND, app.dispatch.now(), {
        "source_scope": "friend_dm", "gist": "asked for the owner", "expires_at": app.dispatch.now() + timedelta(hours=1),
        "source_title": "Sora", "source_msg_id": 1, "said_by": FRIEND, "why": "test", "shadow": False,
    })

    text = await pings.compose(app.dispatch, [{"mind_id": item, "source_chat_id": FRIEND, "reason": ""}])

    assert (text is not None) == kept and bool(app.script.requests) == kept


@pytest.mark.parametrize(("said_first", "kept"), [(MIXED, False), ("yes for 7", True)])
async def test_an_elsewhere_line_is_not_kept_right_after_an_aside(make_app, said_first, kept):
    app = await make(make_app)
    await said(app, said_first)

    item = await app.dispatch.mind.add_happening(FRIEND, "friend_dm", "Sora", "Sorted dinner with Sora.", app.dispatch.now())

    assert (item is not None) == kept


async def test_the_diary_leaves_out_a_chat_that_asked_for_something_to_be_kept_back(make_app):
    app = await make(make_app)
    await approve_chat(app, GROUP - 1, "Book club")
    await said(app, "the ridge hike is on for sunday", chat=GROUP)
    await said(app, "I'm interviewing at the museum, keep that between us", "see you all", chat=GROUP - 1)
    now = app.dispatch.now()

    read = await app.store.reflection_messages(now - timedelta(days=1), now, private=False)

    assert "ridge hike" in read and "museum" not in read and "see you all" not in read


def ctx(app, relay: Relay | None, scope: str = "friend_dm") -> TurnCtx:
    return TurnCtx(scope, FRIEND, FRIEND, app.home, app.store, OWNER, app=app, relay=relay)


def relay(**fields) -> Relay:
    return Relay(**{"asked": True, "guarded": False, "told": False, "pending": False, "him": "(?:him|rowan)"} | fields)


def ledger(result: str | None) -> TurnLedger:
    made = TurnLedger()
    if result is not None:
        made.record({"name": "tell_owner", "arguments": "{}"}, result, ("tell_owner", "{}", 1))
    return made


@pytest.mark.parametrize(("result", "reply", "shown"), [
    (SENT, "Sent it to him!", NOTE_PENDING),
    (SENT, "Done, I've told Rowan.", NOTE_PENDING),
    (SENT, "I passed it on, he knows now.", NOTE_PENDING),
    (f"error: {NOT_QUEUED_ASK}", "Sure, I'll pass it on.", NOTE_NOT_SENT),
    (f"error: {NOT_QUEUED_ASK}", "I've let him know.", NOTE_NOT_SENT),
    (None, "I'll let him know!", NOTE_NOT_SENT),
    (SENT, "I'll let him know.", None),
    (SENT, "Passing it on is queued, not there yet.", None),
    (None, "Nice, have fun at dinner.", None),
])
async def test_the_reply_never_says_more_than_the_note_did(make_app, result, reply, shown):
    app = await make(make_app)
    actions = Actions(bubbles=[Bubble(text=reply)])

    checked = await verify(actions, ledger(result), (), ctx(app, relay()), False)

    assert [bubble.text for bubble in checked.bubbles] == [shown or reply]


async def test_told_lately_backs_an_earlier_telling_and_other_talk_is_left_alone(make_app):
    app = await make(make_app)
    for said_so, state in [
        ("I told him earlier.", relay(told=True, pending=True)),
        ("I already told him, no reply yet.", relay(told=True, pending=True, asked=True)),
        ("I told him to get lost, in my head.", relay(asked=False)),
    ]:
        checked = await verify(Actions(bubbles=[Bubble(text=said_so)]), ledger(None), (), ctx(app, state), False)
        assert [bubble.text for bubble in checked.bubbles] == [said_so]


async def test_an_earlier_queued_ping_does_not_carry_a_new_ask(make_app):
    app = await make(make_app)
    state = relay(pending=True)
    line = "I'll pass it on."
    assert discretion.reply_issue(line, state, []) == discretion.UNBACKED
    checked = await verify(Actions(bubbles=[Bubble(text=line)]), ledger(None), (), ctx(app, state), False)
    assert [bubble.text for bubble in checked.bubbles] == [NOTE_NOT_SENT]
    assert not await stored(app)


async def test_a_refused_second_note_leaves_the_earlier_telling_true(make_app):
    app = await make(make_app)
    refused = ledger("error: You already told the owner about this person's ask and he hasn't answered yet.")
    actions = Actions(bubbles=[Bubble(text="I already told him, no reply yet.")])

    checked = await verify(actions, refused, (), ctx(app, relay(told=True, pending=True)), False)

    assert checked == actions


async def test_secrecy_from_the_owner_is_never_promised(make_app):
    app = await make(make_app)
    actions = Actions(bubbles=[Bubble(text="Good luck with it. He won't see this.")])

    checked = await verify(actions, ledger(None), (), ctx(app, relay(guarded=True, asked=False)), False)

    assert [bubble.text for bubble in checked.bubbles] == [f"Good luck with it.\n{discretion.NO_PROMISE_OF_SECRECY}"]


async def test_an_unbacked_promise_is_put_back_and_the_note_is_then_really_queued(make_app):
    app = await make(make_app)
    await said(app, "tell Rowan yes for 7")
    promise = reply("i'll let him know")
    model = scripted(app, promise, reply(tool_calls=[call("tell_owner", {"text": "Sora says yes for 7.", "reason": "asked"})]),
                     promise)
    turn = ctx(app, await discretion.relay_state(app.store, FRIEND, app.dispatch.now()))

    actions = await run_turn(
        app.client, [{"role": "user", "content": "tell Rowan yes for 7"}], await enabled_tools(app, "friend_dm"), turn,
    )

    assert not model  # all three answers were asked for: the promise was put back once
    assert [bubble.text for bubble in actions.bubbles] == ["i'll let him know"]
    assert [row[0] for row in await stored(app)] == ["Sora says yes for 7."]
