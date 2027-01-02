"""Owner-note discretion and honesty (dom.discretion): what someone asked Dom to keep back is never carried to the
owner by Dom, what they asked him to pass on still is, and nothing is called sent while it is only queued. Every
refusal here has a nearby case that must go through."""

from __future__ import annotations

import json
from datetime import timedelta
from time import thread_time

import httpx
import pytest

from dom import discretion, global_search, pings
from dom.actions import Actions, Bubble
from dom.agent import run_turn
from dom.discretion import NOT_QUEUED_ASK, NOT_QUEUED_REWRITE, NOTE_NOT_SENT, NOTE_PENDING, Relay
from dom.config import BetweenChatsConfig
from dom.llm import ChatClient
from dom.memory_checkup import MEMORY_CHECKUP_TOOL
from dom.memory import service as memory_service
from dom.memory_pass import MemoryPass
from dom.models import StoredMessage
from dom.notes import topic_words
from dom.tools import TurnCtx, enabled_tools
from dom.turn_ledger import TurnLedger, verify
from test_cross_chat import approve_chat, call_tool
from test_memory_edit import _ctx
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
    await app.store.resolve_person(OWNER, None, "Rowan")  # known by name from the owner's own messages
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


@pytest.mark.parametrize("text, hint", [
    (MIXED, True),
    ("tell Rowan yes for 7", True),
    ("7 is too early. tell Rowan I could do 8 pm instead", True),
    ("tell Kai yes for 7", False),
    ("tell Kai yes for 7. keep the interview between us", False),
    ("yes, but keep it between us", False),
    ("please don't tell Rowan about the interview", False),
    ("Rowan's joining us at 7", False),
])
async def test_only_an_explicit_note_for_the_owner_gets_the_relay_hint(make_app, text, hint):
    from test_usage import deliver, online
    from tghelpers import tg, turn_requests

    app = await make(make_app, contents=('{"bubbles":["Okay."]}',))
    await online(app, FRIEND)
    await deliver(app, tg(FRIEND, FRIEND, text))
    context = turn_requests(app)[0]["messages"][-1]["content"]
    assert ("Use tell_owner once" in context) is hint
    assert ("The owner reads that text directly" in context) is hint
    assert context.count("interview") == text.count("interview")
    assert not await stored(app)  # a prompt hint files nothing by itself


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


# ---- words that leave their chat ----------------------------------------------------------------------------------

IMPORTANT = "Yes, tell them 7 works. The museum interview is just between us."
ASIDE = ("museum", "interview")


def told(text: str) -> bool:
    return any(word in (text or "").lower() for word in ASIDE)


@pytest.mark.parametrize(("message", "shared"), [
    (IMPORTANT, "Yes, tell them 7 works"),
    ("let the owner know 7 works. keep the interview between us", "let the owner know 7 works"),
    ("tell your boss yes for 7. keep the interview between us", "tell your boss yes for 7"),
    ("pass this on to Rowan: yes for 7. keep the interview between us", "pass this on to Rowan: yes for 7"),
    ("pass on that I'm going to Leeds on Friday. keep the interview between us",
     "pass on that I'm going to Leeds on Friday"),
    ("forward Rowan the time, 7. keep the interview between us", "forward Rowan the time, 7"),
])
def test_a_request_meant_for_the_owner_is_the_one_quoted(message, shared):
    assert held(message).share == shared


@pytest.mark.parametrize("message", [
    "tell Priya yes for 7. keep the interview between us",
    "can you let Priya know 7 works? keep the interview between us",
    "pass this on to Priya: yes for 7. keep the interview between us",
    "forward Priya the time. keep the interview between us",
    "tell everyone yes for 7. keep the interview between us",
    "relay that to my mum. keep the interview between us",
    "tell Priya I said hi and ask her about Friday. keep the interview between us",
    "tell them I'm interviewing at the museum. the interview is just between us",
])
def test_a_request_for_someone_else_or_one_carrying_the_aside_is_never_quoted(message):
    read = held(message)
    assert read.any and not read.share


@pytest.mark.parametrize("message", [
    "tell Priya yes for 7", "pass this on to Priya: yes for 7", "tell Rowan the museum interview went well",
])
async def test_with_nothing_held_a_note_goes_as_dom_wrote_it(make_app, message):
    app = await make(make_app)
    await said(app, message)

    assert (await note(app, "Sora says the museum interview went well.")).startswith(SENT)

    [(text, _, _, _)] = await stored(app)
    assert text == "Sora says the museum interview went well."


async def test_the_important_case_leaves_the_aside_out_of_the_note_the_ask_and_what_reaches_the_owner(make_app):
    app = await make(make_app)
    await said(app, IMPORTANT)

    assert (await note(app, "7 works, and Sora has a museum interview", "a museum interview")).startswith(SENT)
    assert await app.dispatch.cross_chat.process_one()

    assert [text for text, *_ in await stored(app)] == [
        'Sora in a DM with me asked me to pass this on: "Yes, tell them 7 works"']
    rows = await app.store._run(lambda: [tuple(row) for table in ("cross_chat", "mind") for row in
                                        app.store._conn.execute(f"SELECT * FROM {table}")])
    assert not told(repr(rows)) and not told(repr(app.bot.of("send", OWNER)))
    assert "7 works" in repr(app.bot.of("send", OWNER))


def capturing(app, content: str = '{"ops": []}') -> list[str]:
    """A model that answers every call the same way; returns what each call was shown."""
    seen: list[str] = []

    def handler(request):
        seen.append(request.content.decode())
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": content}}]})

    app.client = ChatClient(app.config.models["chat"], None, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return seen


@pytest.mark.parametrize("layered", [False, True])
@pytest.mark.parametrize(("message", "aside_read"), [
    ("Yes, tell them 7 works. The orchid auction is just between us.", False),
    ("Yes, tell them 7 works. I have an orchid auction.", True),  # the control: nothing was asked to be kept
])
async def test_the_memory_pass_never_reads_what_was_held(make_app, layered, message, aside_read):
    app = await make(make_app)
    if layered:
        app.config = app.config.model_copy(update={"memory": app.config.memory.model_copy(update={"layered": True})})
        await memory_service.start(app)
    seen = capturing(app)
    await said(app, message)

    assert await MemoryPass(app).run(FRIEND)

    assert "7 works" in seen[0] and ("orchid" in seen[0]) is aside_read


@pytest.mark.parametrize(("gist", "kept"), [("ask whether 7 worked out", True), ("ask how the interview went", False)])
async def test_a_follow_up_never_carries_what_was_held(make_app, gist, kept):
    app = await make(make_app)
    await said(app, IMPORTANT)
    due = (app.dispatch.now() + timedelta(days=2)).strftime("%Y-%m-%dT18:00")

    found = await app.dispatch.follow_ups.notice(
        FRIEND, "friend_dm", json.dumps({"ops": [], "mind": [{"msg": 1, "gist": gist, "due": due}]}))

    gists = await app.store._run(lambda: [row[0] for row in app.store._conn.execute("SELECT gist FROM mind")])
    assert bool(found) is kept and not told(repr(gists))


@pytest.mark.parametrize("reason", ["They asked", "question", discretion.SHARE_REASON])
async def test_a_request_made_after_something_was_noted_still_holds_it_back(make_app, reason):
    app = await make(make_app)
    await said(app, "I have a museum interview on Friday", ago=40)
    now = app.dispatch.now()
    await app.dispatch.mind.add_happening(FRIEND, "friend_dm", "Sora", "Sora has a museum interview", now, msg_id=1)
    assert told(await app.dispatch.mind.block_for(OWNER, "owner_dm", now))
    assert (await note(app, "Sora has a museum interview on Friday.", reason)).startswith(SENT)
    due = (now + timedelta(days=2)).strftime("%Y-%m-%dT18:00")
    [follow_up] = await app.dispatch.follow_ups.notice(
        FRIEND, "friend_dm",
        json.dumps({"ops": [], "mind": [{"msg": 1, "gist": "ask how the interview went", "due": due}]}))

    await said(app, "keep the interview between us", start=2)

    assert not told(await app.dispatch.mind.block_for(OWNER, "owner_dm", app.dispatch.now()))
    assert not told(await app.dispatch.cross_chat._number_follow_ups(
        [item for item in await app.dispatch.cross_chat._open_follow_ups()]))
    item = await app.store.mind_item(follow_up)
    assert await app.dispatch.follow_ups._gone({**item, "target_chat_id": OWNER}) is not None
    await app.dispatch.cross_chat.process_one()  # the note still waiting is not sent
    assert not told(repr(app.bot.of("send", OWNER)))
    assert [status for _, _, status, _ in await stored(app)] == ["dropped"]
    from test_owner_events import events

    assert not told(repr(await events(app)))
    transcript = app.store.home / "transcripts" / f"{OWNER}.jsonl"
    assert not transcript.exists() or not told(transcript.read_text())


@pytest.mark.parametrize("indexed", [False, True])
async def test_dom_searching_from_the_owners_dm_finds_no_aside_and_the_dashboard_still_does(make_app, indexed):
    app = await make(make_app)
    await said(app, IMPORTANT)
    await said(app, "the museum cafe does good coffee", chat=GROUP)
    index = app.knowledge if indexed else None

    await app.knowledge.refresh()

    async def search(**kwargs):
        found = await global_search.search_all(app.store, app.home, "museum", knowledge=index, **kwargs)
        return " | ".join(hit.text for hit in found["chat"])

    assert "interview" not in (await search(discreet=True)).lower()
    assert "coffee" in await search(discreet=True)  # another chat's own words are untouched
    assert "interview" in (await search()).lower()  # the owner's own search of the page


async def read_as_leaving(app, chat: int = FRIEND) -> list[str]:
    batch = await app.store.get_memory_batch(chat, 100)
    return [m.text for m in await discretion.without_asides(app.store, chat, batch, app.dispatch.now())]


async def test_everything_said_around_a_request_stays_in_the_chat(make_app):
    app = await make(make_app)
    await said(app, "tickets are booked for Saturday", start=1, ago=50)
    await said(app, "Nice.", start=2, role="assistant", ago=49)
    await said(app, "I'm seeing a consultant on Monday. They found something. Keep this between us",
               "also the museum offered 70k", "tell them 7 works", start=3, ago=20)
    await said(app, "That sounds like a lot to carry. 70k is good though.", start=6, role="assistant", ago=19)
    await said(app, "what's a good film?", start=7, ago=2)

    assert await read_as_leaving(app) == [
        "tickets are booked for Saturday", "Nice.", "", "", "tell them 7 works", "", "what's a good film?"]


@pytest.mark.parametrize("messages", [
    ("I have a museum interview", "tell them 7 works"),
    ("keep the museum interview between us", "ok you can tell him now"),
])
async def test_without_a_standing_request_messages_leave_as_written(make_app, messages):
    app = await make(make_app)
    await said(app, *messages)

    assert await read_as_leaving(app) == list(messages)


async def test_what_was_heard_or_seen_in_a_held_message_stays_too(make_app):
    app = await make(make_app)
    media = json.dumps({"kind": "voice", "transcript": "I have a museum interview, keep that between us"})
    await app.store.record_new_message(StoredMessage(
        chat_id=str(FRIEND), msg_id=1, sender_user_id=FRIEND, sender_name="Sora", media_json=media,
        visibility_scope=app.store.visibility_for(str(FRIEND)), text="[voice]", created_at=app.dispatch.now().isoformat(),
    ))

    [message] = await discretion.without_asides(
        app.store, FRIEND, await app.store.get_memory_batch(FRIEND, 10), app.dispatch.now())

    assert not told(message.text) and not told(message.media_json)


async def test_night_noticings_read_a_group_without_its_asides(make_app):
    app = await make(make_app)
    await said(app, IMPORTANT, chat=GROUP)
    now = app.dispatch.now()

    _, rows = await app.store.noticing_messages_since(now - timedelta(hours=1), now)
    rows = await discretion.withheld_rows(app.store, rows, now)

    assert [row["text"] for row in rows] == ["Yes, tell them 7 works."]


@pytest.mark.parametrize("answer", ["yes", "tell him yes for 7"])
async def test_an_answer_confirmed_after_the_aside_still_goes(make_app, answer):
    app = await make(make_app)
    await said(app, "the museum interview is just between us", start=1, ago=30)
    await said(app, "Understood. Shall I tell them 7 works?", start=2, role="assistant", ago=29)
    await said(app, answer, start=3)

    assert (await note(app, "Sora says yes for 7.")).startswith(SENT)
    assert await app.dispatch.cross_chat.process_one()

    assert "yes for 7" in repr(app.bot.of("send", OWNER)) and not told(repr(app.bot.of("send", OWNER)))


async def test_a_later_aside_about_something_else_leaves_a_waiting_note_to_go(make_app):
    app = await make(make_app)
    await said(app, "7 works")
    assert (await note(app, "Sora says 7 works.")).startswith(SENT)
    await said(app, "Separately, keep the orchid auction between us", start=2, ago=1)

    assert await app.dispatch.cross_chat.process_one()

    assert "7 works" in repr(app.bot.of("send", OWNER))


@pytest.mark.parametrize(("message", "found"), [(IMPORTANT, 0), ("I have a museum interview", 1)])
async def test_a_memory_checkup_reads_a_friends_chat_without_the_aside(make_app, message, found):
    app = await make(make_app)
    app.config = app.config.model_copy(update={"memory_self_edit": True})
    await said(app, message)

    shown = json.loads(await MEMORY_CHECKUP_TOOL.handler({"chat": str(FRIEND), "about": "museum"}, _ctx(app)))

    assert shown["others_saying_it"]["count"] == found


async def test_the_diary_also_hears_a_request_made_in_a_voice_note(make_app):
    app = await make(make_app)
    await said(app, "the museum called", chat=GROUP, start=1, ago=5)
    media = json.dumps({"kind": "voice", "transcript": "keep that between us"})
    await app.store.record_new_message(StoredMessage(
        chat_id=str(GROUP), msg_id=2, sender_user_id=FRIEND, sender_name="Sora", media_json=media,
        visibility_scope=app.store.visibility_for(str(GROUP)), text="[voice]", created_at=app.dispatch.now().isoformat(),
    ))
    now = app.dispatch.now()

    assert await app.store.reflection_messages(now - timedelta(hours=1), now + timedelta(minutes=1), private=False) == ""


# ---- letting go ----------------------------------------------------------------------------------------------------

HOLD = "keep the museum interview between us"


@pytest.mark.parametrize("release", [
    "you can tell him now", "ok you can tell Rowan now.", "Alright, it's fine to tell them now!",
    "feel free to share it with your boss now", "thanks. you can tell him now",
    "you can tell him now. tell Rowan yes for 7", "Priya keeps asking. you can tell Rowan now",
])
def test_a_direct_release_to_the_owner_lets_the_one_held_subject_go(release):
    read = held(HOLD, release)
    assert not read.any and not read.leaks("Sora has a museum interview")
    assert read.share in ("", "tell Rowan yes for 7")  # nothing said before is quoted


@pytest.mark.parametrize("later", [
    "You can tell Priya about dinner now", "you can tell him about dinner now", "you can tell Priya now",
    'she wrote "you can tell him now"', "“you can tell him now”", "> you can tell him now",
    "I don't think you can tell him now", "I don't think - you can tell him now", "not sure you can tell him now",
    "she said you can tell him now", "she said, you can tell him now", "you can't tell him now",
    "you can tell him now?", "you can tell him now if she says yes", "can you tell him now", "you can share it now",
    "I don't think you can tell him about the interview now", "tell Priya hi. you can tell her now",
    "you can tell Priya about the interview now", "you can tell him about dinner, not the interview, now",
    "Priya keeps asking. you can tell her now", "you can tell them now. Sam and Ana are waiting.",
])
def test_nothing_else_lets_the_interview_go(later):
    read = held(HOLD, later)
    assert read.any and read.leaks("Sora has a museum interview")
    assert "museum" not in read.share and "don't think" not in read.share and "wrote" not in read.share


@pytest.mark.parametrize("holds_", [
    (HOLD, "also keep the raise private"),
    ("keep the interview and the raise between us",),
    ("I have a museum interview", "keep that between us", "don't tell him about the diagnosis"),
    ("keep the museum interview between us. keep the raise private",),
    ("don't tell anyone yet. keep the museum interview between us. keep the raise private",),
])
def test_a_bare_release_never_clears_more_than_one_subject(holds_):
    read = held(*holds_, "you can tell him now")
    assert read.any and read.leaks("Sora has a museum interview") and not read.share


@pytest.mark.parametrize("messages", [
    ("keep the museum interview between you and me", "you can tell him now"),
    (HOLD, "I don't think you can tell him now", "you can tell him now?", "ok you can tell him now"),
])
def test_one_subject_stays_releasable_however_it_was_asked(messages):
    assert not held(*messages).any


@pytest.mark.parametrize("aside", ["Priya keeps asking", "Priya doesn't think you can tell her now"])
def test_a_change_of_subject_needs_the_owner_named_to_release_a_hold(aside):
    conversation = (HOLD, aside)
    assert held(*conversation, "you can tell her now").leaks("museum interview")
    assert not held(*conversation, "you can tell Rowan now").leaks("museum interview")


def test_a_release_in_the_same_message_as_the_request_or_by_someone_else_lets_nothing_go():
    assert held(f"{HOLD}. you can tell him now").leaks("a museum interview")
    other = discretion.read([(FRIEND, "Sora", HOLD), (333, "Ana", "you can tell him now")], NAMES)
    assert other.leaks("a museum interview")


def test_text_approved_by_name_is_quoted_and_only_that_is_let_go():
    read = held(HOLD, "keep the raise private", "you can tell him about the raise now")
    assert read.share == "you can tell him about the raise now"
    assert not read.leaks("Sora got a raise") and read.leaks("Sora has a museum interview")


async def test_history_read_after_a_direct_release_returns_the_held_words_and_nothing_else_from_around_them(make_app):
    app = await make(make_app)
    await said(app, "I have a museum interview", "keep that between us", start=1, ago=30)
    await said(app, "Of course.", start=3, role="assistant", ago=29)
    await said(app, "you can tell him now", start=4)

    assert await read_as_leaving(app) == [
        "I have a museum interview", "keep that between us", "", "you can tell him now"]


async def test_a_release_never_frees_other_words_said_around_the_request(make_app):
    app = await make(make_app)
    await said(app, "my tests came back bad", "keep the museum interview between us", start=1, ago=30)
    await said(app, "Of course.", start=3, role="assistant", ago=29)
    await said(app, "ok you can tell him now", start=4)

    assert await read_as_leaving(app) == [
        "", "keep the museum interview between us", "", "ok you can tell him now"]


@pytest.mark.parametrize(("later", "found"), [
    ("you can tell him now", True),
    ("I don't think you can tell him now", False),
    ('she wrote "you can tell him now"', False),
    ("you can tell him about dinner now", False),
])
async def test_the_owner_search_and_the_note_follow_the_same_release(make_app, later, found):
    app = await make(make_app)
    await said(app, HOLD, start=1, ago=30)
    await said(app, "Of course.", start=2, role="assistant", ago=29)
    await said(app, later, start=3)

    hits = await global_search.search_all(app.store, app.home, "museum", discreet=True)

    assert any("interview" in hit.text for hit in hits["chat"]) is found
    assert (await discretion.for_chat(app.store, FRIEND, app.dispatch.now())).leaks("a museum interview") is not found


@pytest.mark.parametrize("flags", [{"forwarded": True}, {"is_bot": True}])
async def test_someone_elses_release_lets_nothing_go(make_app, flags):
    app = await make(make_app)
    await said(app, HOLD)
    await app.store.record_new_message(StoredMessage(
        chat_id=str(FRIEND), msg_id=2, sender_user_id=FRIEND, sender_name="Sora", text="It's fine to tell him now",
        visibility_scope=app.store.visibility_for(str(FRIEND)), created_at=app.dispatch.now().isoformat(),
        **({"is_bot": True} if flags.get("is_bot") else {}),
    ))
    if flags.get("forwarded"):
        await app.store._run(lambda: app.store._conn.execute("UPDATE messages SET forwarded = 1 WHERE msg_id = 2"))

    assert "interview" not in " ".join(await read_as_leaving(app))
    assert (await discretion.for_chat(app.store, FRIEND, app.dispatch.now())).leaks("a museum interview")


# ---- how long a message takes to read ------------------------------------------------------------------------------

# What one message may be full of. Read on the event loop, so nobody's message may hold everyone else up.
RUNS = (
    "a", "ab ", " ", "\t", "\n", " \n", ",", ", ", "',", ": ", ".", ". ", "- ", " \u2014 ", "'", "\u2019", "1", "1,000 ", "9k ", "_", "@a", "[", "é",
    "日", "ok, ", "please ", "can you please ", "you can tell ", "fine to say ", "keep ", "keep it ", "don't ", "don't tell him, ",
    "\u2014 i ", "between ", "forget ", "forget that ", "want a ", "about the ", "until a ", "what i ", "hide a ", "stay a ", "not ", "s", "sh", "take it ",
    "can't ", "delete a ", "delete a list ", "delete the ", "in the group ",
)


def slow_run(read) -> str | None:
    """The first run of which four times as much takes `read` far more than four times as long. Compared with itself and
    never with a clock, so a slow machine changes nothing: 4 is in step with the length, 16 goes with its square."""
    def took(run: str, size: int) -> float:
        text = (run * size)[:size]
        start = thread_time()
        read(text)
        return thread_time() - start

    def grows(run: str) -> bool:
        if took(run, 2400) < 0.001:
            return False  # too quick to compare, and too quick to matter
        return min(took(run, 2400) for _ in range(3)) > 9 * min(took(run, 600) for _ in range(3))

    return next((run for run in RUNS if grows(run) and grows(run)), None)


@pytest.mark.parametrize("read", [
    discretion.clauses, discretion.holds, discretion._not_theirs, topic_words, lambda text: discretion.read([(FRIEND, "Kit", text)]),
], ids=["clauses", "holds", "not theirs", "topic words", "read"])
def test_a_long_message_takes_time_in_step_with_its_length(read):
    assert slow_run(read) is None
