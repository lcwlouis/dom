"""A running desktop lookup, everyday chat and a Telegram reply to a partially delivered answer."""

import asyncio
import json

import httpx
import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage

from dom.desktop.worker import DesktopWorker
from dom.social import conversation_cue
from test_agent import call, reply, said
from test_desktop_worker import Sandbox, adopt, wait_task
from test_revision_journey import deliveries, owner_turn
from test_social import NOW, row
from test_turn_effects import Model, owner_message, sent_texts
from test_usage import chat, deliver, online
from tghelpers import BOT_USER, FRIEND, GROUP, OWNER, tg

BRIEF = "Read the pickup time for parcel Lilac-73 on the open page."
RESULT = "Lilac-73 is ready at 4 pm."
FIRST = "Still checking the pickup time."
SECOND = "The page hasn't loaded yet."
GAP = "reply to message 3 may be missing"


class Lookup(Model):
    def __init__(self):
        super().__init__()
        self.worker_requests = []

    async def __call__(self, request):
        body = json.loads(request.content)
        if any(tool["function"]["name"] == "finish" for tool in body.get("tools", [])):
            self.worker_requests.append(body)
            if len(self.worker_requests) == 1:
                return reply(tool_calls=[call("read_page", {})])
            return reply(tool_calls=[call("finish", {"result": RESULT, "outcome": "done"})])
        if "tools" not in body and "Your desktop task" in json.dumps(body):
            return reply(said(RESULT))
        return await super().__call__(request)


class ParcelPage(Sandbox):
    def __init__(self):
        self.reading = asyncio.Event()
        self.release = asyncio.Event()
        self.reads = 0

    async def markdown(self):
        self.reads += 1
        self.reading.set()
        await self.release.wait()
        return {"markdown": RESULT}


def test_only_a_visible_reply_to_this_question_can_link_a_followup_to_an_interruption():
    question = row(3, "Which time?", thread_id=73)
    partial = row(4, FIRST, assistant=True, reply_to_msg_id=3, thread_id=73)
    followup = row(5, "And?", reply_to_msg_id=4, thread_id=73)

    def cue(bubble):
        return conversation_cue(GROUP, "group", [question, bubble, followup], followup, NOW,
                                work_open=False, reply_gap=3)

    assert GAP in cue(partial)
    for change in ({"reply_to_msg_id": 2}, {"is_edited": True}, {"prompt_hidden": True}, {"is_deleted": True},
                   {"forwarded": True}, {"thread_id": None}, {"chat_id": str(OWNER)}):
        assert GAP not in cue(partial.model_copy(update=change)), change


@pytest.mark.parametrize(("cut_short", "quote_status"), [
    pytest.param(True, True, id="partial"), pytest.param(False, True, id="complete"),
    pytest.param(True, False, id="different-reply"),
])
async def test_following_up_on_a_partial_answer_during_a_lookup(make_app, cut_short, quote_status):
    app = make_app()
    await online(app, OWNER)
    await online(app, FRIEND)
    page = ParcelPage()
    worker = adopt(app, DesktopWorker(app, page))
    model = Lookup()
    async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as http:
        app.client = chat(http, app)
        await owner_turn(app, model, 1, BRIEF, reply(tool_calls=[call("start_desktop_task", {"brief": BRIEF})]),
                         reply(said("I'll check the parcel page.")))
        await asyncio.wait_for(page.reading.wait(), 10)
        task, = await app.store.desktop_tasks(OWNER)
        assert task["status"] == "running" and task["brief"] == BRIEF
        status = call("desktop_task_control", {"action": "status", "id": task["public_id"]})

        joke = "That biscuit has a better social life than me."
        await owner_turn(app, model, 2, "My biscuit just went for a swim in my tea.", reply(said(joke)))
        assert sent_texts(app)[-1] == joke
        assert "without a status recap" in str(model.requests[-1]["messages"])
        original_send = app.bot.send_message

        async def send(chat_id, text, **kwargs):
            if cut_short and text == SECOND:
                raise TelegramRetryAfter(method=SendMessage(chat_id=chat_id, text=text), message="flood", retry_after=60)
            return await original_send(chat_id, text, **kwargs)

        app.bot.send_message = send
        outgoing = await owner_turn(app, model, 3, "Any word on that parcel?", reply(tool_calls=[status]),
                                    reply(json.dumps({"bubbles": [{"text": FIRST}, {"text": SECOND}]})))
        assert [row[2] for row in outgoing] == ([FIRST] if cut_short else [FIRST, SECOND])
        running, = [json.loads(part["content"]) for part in model.requests[-1]["messages"] if part["role"] == "tool"]
        assert running["id"] == task["public_id"] and running["status"] == "running"
        assert "unchecked_result" not in running
        assert not await app.store.pending_sends(OWNER)
        assert await app.store.get_unread(OWNER) == (0, None)
        app.dispatch.now.advance(minutes=1)

        # The same message number in another chat must neither inherit nor consume the owner's cue.
        model.responses.append(reply(said("Good morning!")))
        await deliver(app, tg(FRIEND, FRIEND, "Hi!", msg_id=3).model_copy(update={"date": app.dispatch.now()}))
        assert sent_texts(app, FRIEND) == ["Good morning!"]
        assert all(marker not in str(model.requests[-1]["messages"])
                   for marker in (GAP, "Lilac-73", FIRST, SECOND, joke, task["public_id"]))

        window = await app.store.get_recent_chat_window(OWNER)
        quoted, = [row for row in window if row.text == (FIRST if quote_status else joke)]
        assert quoted.reply_to_msg_id == (3 if quote_status else 2)
        target = tg(OWNER, BOT_USER.id, quoted.text, msg_id=quoted.msg_id).model_copy(update={"from_user": BOT_USER})
        answer = "Still running. No confirmed time yet." if quote_status else "Pool party for one."
        question = "And?" if quote_status else "What kind of party?"
        model.responses.append(reply(said(answer)))
        await deliver(app, owner_message(app, 6000, question).model_copy(update={"reply_to_message": target}))
        assert sent_texts(app)[-1] == answer
        prompt = model.requests[-1]["messages"][-1]["content"]
        assert (GAP in prompt) == (cut_short and quote_status)
        assert (SECOND in prompt) == (not cut_short)
        assert RESULT not in prompt
        assert await app.store.desktop_tasks(OWNER) == [task]

        await owner_turn(app, model, 6001, "I'm off for a nap.", reply(said("sleep well")))
        assert GAP not in str(model.requests[-1]["messages"])
        page.release.set()
        await wait_task(worker)
        assert RESULT in str(model.worker_requests[-1])
        assert sent_texts(app)[-1] == RESULT and sent_texts(app).count(RESULT) == 1
        settled, = await app.store.desktop_tasks(OWNER)
        assert settled["status"] == "done" and settled["result"] == RESULT
        await app.desktop_worker.close()
        await app.dispatch.close()
        app.store.close()

        # Coming back after restart uses the same task, without another lookup or completion report.
        back = make_app()
        back.bot._next_id = app.bot._next_id
        adopt(back, DesktopWorker(back, page))
        back.client = chat(http, back)
        back.dispatch.now.advance(minutes=45)
        await online(back, OWNER)
        await back.desktop_worker.recover()
        answer = "The page listed pickup at 4 pm."
        await owner_turn(back, model, 6002, "Back! What did you find?", reply(tool_calls=[status]), reply(said(answer)))
        record, = [json.loads(part["content"]) for part in model.requests[-1]["messages"] if part["role"] == "tool"]
        assert record["id"] == task["public_id"] and record["status"] == "done"
        assert record["unchecked_result"] == RESULT and "checks" not in record
        assert sent_texts(back) == [answer]
        assert await back.store.desktop_tasks(OWNER) == [settled]
        assert not await back.store.turn_effects(OWNER)
        assert len(model.worker_requests) == 2 and page.reads == 1
        saved, _ = await back.store.get_recent_chat_messages(OWNER, include_reports=True)
        # Talk keeps the worker receipt in place of Telegram's completion bubble.
        receipt, = [message for message in saved if message.origin == "task-report"]
        assert task["public_id"] in receipt.text and RESULT in receipt.text
        history = [message.text for message in reversed(saved) if message.role == "assistant"]
        assert history == [*sent_texts(app)[:-1], answer]
        friend, _ = await back.store.get_recent_chat_messages(FRIEND, include_reports=True)
        assert [message.text for message in reversed(friend)] == ["Hi!", "Good morning!"]
        assert all(delivery[1] == OWNER for delivery in deliveries(back))
