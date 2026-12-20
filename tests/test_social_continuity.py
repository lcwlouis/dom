"""Turn-local references in real opener and chat prompts, using scripted responses only."""

from datetime import timedelta

import pytest

from dom.social import conversation_cue
from test_openers import NO_RESPONSE, always_try
from test_social import NOW, row
from test_turn_effects import owner_message, sent_texts
from test_usage import deliver, online
from tghelpers import FRIEND, GROUP, OWNER, turn_requests


def turn_note(request):
    return request["messages"][-1]["content"].split("</chat_window>", 1)[1]


def test_replying_to_your_original_question_can_pick_up_the_unanswered_part():
    question = row(1, "Can I freeze soup? How should I label it?")
    part = row(2, "Freezing works.", assistant=True, reply_to_msg_id=1)
    followup = row(3, "And the other bit?", reply_to_msg_id=1)

    def cue(first=question, answer=part):
        return conversation_cue(GROUP, "group", [first, answer, followup], followup, NOW, work_open=False)

    assert "their message 1 and your message 2" in cue()
    assert "missing or incomplete" not in cue()  # no evidence of interrupted delivery
    for change in ({"sender_user_id": OWNER}, {"is_edited": True}, {"forwarded": True}, {"thread_id": 8}):
        assert not cue(first=question.model_copy(update=change))
    for change in ({"reply_to_msg_id": 7}, {"reply_to_msg_id": None}, {"prompt_hidden": True},
                   {"is_edited": True}, {"forwarded": True}):
        assert not cue(answer=part.model_copy(update=change))


@pytest.mark.parametrize("target", [None, 1, 2])
def test_interruption_points_only_to_the_part_that_arrived(target):
    question = row(1, "What did you find?")
    part = row(2, "The craft booklet has the instructions.", assistant=True, reply_to_msg_id=1)
    followup = row(3, "Still here.", reply_to_msg_id=target)

    def cue(answer):
        return conversation_cue(GROUP, "group", [question, answer, followup], followup, NOW,
                                work_open=False, reply_gap=1)

    note = cue(part)
    assert "reply to message 1 may be missing" in note and "your message 2" in note
    assert "never repeat an action" in note and part.text not in note
    for change in ({"reply_to_msg_id": 7}, {"forwarded": True}, {"is_edited": True},
                   {"prompt_hidden": True}, {"visibility_scope": "owner_private"}):
        other = cue(part.model_copy(update=change))
        assert "your message 2" not in other
        if target == 2:
            assert not other


async def test_changing_subject_and_quoting_the_social_question_during_a_build(make_app):
    app = make_app(contents=('{"bubbles":[{"text":"Freezing works."}]}',
                             '{"bubbles":[{"text":"Write the date on the lid."}]}'))
    await online(app, OWNER)
    task = await app.store.enqueue_desktop_task(OWNER, "Make a counter")
    await app.store.update_desktop_task(task, OWNER, ("queued",), "running")
    before = await app.store.get_desktop_task(OWNER, task)
    question = owner_message(app, 1, "Can I freeze soup? How should I label it?")
    await deliver(app, question)
    await deliver(app, owner_message(app, 6000, "And the other bit?").model_copy(update={"reply_to_message": question}))
    first, second = turn_requests(app)
    for request in (first, second):
        note = turn_note(request)
        assert "without a status recap or a work aside" in note and "promised updates when due" in note
        assert "Make a counter" in note and "running" in note
    assert "their message 1 and your message 5001" in turn_note(second)
    assert sent_texts(app) == ["Freezing works.", "Write the date on the lid."]
    assert await app.store.get_desktop_task(OWNER, task) == before


@pytest.mark.parametrize("text,response", [
    ("Check back with me later about the snail's name.", '{"bubbles":[{"text":"Did the snail get a name?"}]}'),
    ("Going to read for a while, please give me space.", NO_RESPONSE),
])
async def test_regular_opener_considers_their_invitation_without_assuming_one(make_app, text, response):
    app = make_app(contents=(response,))
    await online(app, OWNER)
    openers, now = always_try(app)
    for message in (row(1, text, chat=OWNER, sender_user_id=OWNER),
                    row(2, "Okay", chat=OWNER, assistant=True, reply_to_msg_id=1)):
        await app.store.record_new_message(message.model_copy(update={
            "created_at": (now() - timedelta(minutes=45)).isoformat(),
        }))
    await app.store.mark_chat_read(OWNER, 1)
    await openers.maybe(now())
    [request] = turn_requests(app)
    note = turn_note(request)
    assert "their message 1" in note and text not in note
    assert "explicitly invited" in note and "silence" in note and "no_response" in note
    assert len(app.bot.of("send", OWNER)) == int(response != NO_RESPONSE)


@pytest.mark.parametrize("change", [
    {"sender_user_id": FRIEND}, {"thread_id": 9}, {"forwarded": True}, {"is_bot": True},
    {"is_edited": True}, {"created_at": (NOW - timedelta(hours=4)).isoformat()},
])
async def test_opener_does_not_attribute_an_ambiguous_or_old_invitation(make_app, change):
    app = make_app(contents=(NO_RESPONSE,))
    await online(app, OWNER)
    openers, now = always_try(app)
    message = row(1, "Ask me later", chat=OWNER, sender_user_id=OWNER,
                  created_at=(now() - timedelta(minutes=50)).isoformat())
    await app.store.record_new_message(message.model_copy(update=change))
    await app.store.mark_chat_read(OWNER, 1, thread_id=change.get("thread_id"))
    await openers.maybe(now())
    [request] = turn_requests(app)
    assert "their message 1" not in turn_note(request)
