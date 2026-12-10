"""A turn that fails after a tool ran (a model error on the next call) is composed again on retry. The retry reuses the
failed attempt's finished tool results, as a restart after a newer message does, so a send is never made twice."""

import httpx

from dom.presence import parse_habits
from dom.telegram.handlers import handle_message
from test_agent import Script, call, reply, said
from test_cross_chat import approve_chat
from test_usage import chat
from tghelpers import FRIEND, OWNER, drain_dispatch, tg

SEND = call("message_chat", {"chat": "Hi", "text": "lunch is at 2", "reason": "He asked"})
FAILS = [httpx.Response(500, json={})] * 3  # one model call's three tries


async def owner_turns(make_app, *responses):
    app = make_app()
    await approve_chat(app, FRIEND, "Hi")
    await app.store.set_chat_auth_status(OWNER, "approved")
    await app.dispatch.presence.go_online(OWNER, parse_habits(""))
    script = Script(*responses)
    app.client = chat(httpx.AsyncClient(transport=httpx.MockTransport(script)), app)
    return app, script


async def say(app, msg_id, text):
    await handle_message(app, tg(OWNER, OWNER, text=text, msg_id=msg_id))
    await drain_dispatch(app.dispatch)


async def test_a_turn_retried_after_a_model_error_does_not_send_to_another_chat_twice(make_app):
    app, script = await owner_turns(
        make_app, reply(tool_calls=[SEND]), *FAILS,  # the send ran, then the turn failed
        reply(tool_calls=[SEND]), reply(said("told them")),  # the retry composes the same turn again
    )
    await say(app, 1, "tell Hi lunch is at 2")
    assert (await app.store.get_unread(OWNER))[0] == 1  # the failed turn waits for a retry
    await say(app, 2, "?")
    assert not script.responses and (await app.store.get_unread(OWNER))[0] == 0
    [item] = await app.store.cross_chat_items()
    assert item["text"] == "lunch is at 2" and len(await app.proposals.pending()) == 1
    assert not app.dispatch._failed_tools


async def test_a_turn_given_up_on_keeps_no_tool_results_for_a_later_turn(make_app):
    app, _ = await owner_turns(make_app, *[response for _ in range(3) for response in (reply(tool_calls=[SEND]), *FAILS)])
    for msg_id in (1, 2, 3):
        await say(app, msg_id, "tell Hi lunch is at 2")
    assert (await app.store.get_unread(OWNER))[0] == 0  # given up after three failures
    assert not app.dispatch._failed_tools
