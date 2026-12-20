"""Real dispatch and local continuity cues, with no external model or transport."""

import json
from datetime import timedelta
from pathlib import Path

import pytest
from test_turn_effects import owner_message, sent_texts
from test_usage import deliver, online
from tghelpers import FRIEND, GROUP, OWNER, Clock, turn_requests

from dom.eval.social_continuity import load_cases
from dom.models import StoredMessage
from dom.social import conversation_cue, unanswered_opener

CASES = load_cases(Path(__file__).parent / "fixtures/social_continuity/windows.jsonl")
NOW = Clock()()


def row(n, text, *, chat=GROUP, assistant=False, **changes):
    message = StoredMessage(
        chat_id=str(chat), msg_id=n, sender_user_id=None if assistant else FRIEND, text=text,
        role="assistant" if assistant else "user", is_bot=assistant, visibility_scope=f"chat:{chat}",
        created_at=(NOW - timedelta(minutes=10-n)).isoformat(),
    )
    return message.model_copy(update=changes)


@pytest.mark.parametrize("case", [
    case for case in CASES if case["moment"] in
    {"closing", "unanswered-topic", "callback-in-scope", "humour-invited", "task-interruption", "task-failed"}
], ids=lambda case: case["id"])
def test_cues_use_only_visible_message_references_in_both_styles(case):
    messages = [row(i, item["text"], chat=OWNER, assistant=item["speaker"] == "Dom", sender_user_id=OWNER)
                for i, item in enumerate(case["window"], 1)]
    work = case.get("task", {}).get("state") == "running"
    cue = conversation_cue(OWNER, "owner_dm", messages, messages[-1], NOW, work_open=work)
    assert "their message 1 and your message 2" in cue
    assert "question you still owe" in cue and "goodbye" in cue
    assert all(message.text not in cue for message in messages)
    assert ("everyday chat" in cue) == work


@pytest.mark.parametrize("change", [
    {"thread_id": 2}, {"chat_id": str(OWNER)}, {"visibility_scope": "owner_private"},
    {"is_deleted": True}, {"prompt_hidden": True}, {"is_command": True},
    {"created_at": (NOW - timedelta(hours=3)).isoformat()}, {"created_at": "invalid"}, {"reply_to_msg_id": 500},
])
def test_context_breaks_the_pair(change):
    user, dom, newest = row(1, "tea"), row(2, "which?", assistant=True, **change), row(3, "hello")
    assert not conversation_cue(GROUP, "group", [user, dom, newest], newest, NOW, work_open=True)


def test_only_the_same_speaker_and_their_own_exchange():
    first, dom, newest = row(1, "tea"), row(2, "which?", assistant=True), row(3, "hello")
    for change in ({"sender_user_id": OWNER}, {"forwarded": True}, {"is_bot": True}, {"reply_to_msg_id": 50}):
        last = newest.model_copy(update=change)
        assert not conversation_cue(GROUP, "group", [first, dom, last], last, NOW, work_open=True)
    addressed = newest.model_copy(update={"reply_to_msg_id": 2})
    pair = [first, dom, row(4, "or coffee?", assistant=True), addressed]
    cue = conversation_cue(GROUP, "group", pair, addressed, NOW, work_open=True)
    assert "your message 2" in cue and "work" not in cue.lower()
    assert not conversation_cue(GROUP, "group", [first, dom, *[newest] * 12], newest, NOW, work_open=False)


def test_delivery_gap_requires_a_recent_visible_question_from_the_same_person_in_this_topic():
    question = row(1, "untrusted text", thread_id=42)
    followup = row(2, "still waiting", thread_id=42)

    def cue(*window):
        return conversation_cue(GROUP, "group", window, window[-1], NOW, work_open=False, reply_gap=1)

    gap = cue(question, followup)
    assert "reply to message 1 may be missing" in gap
    assert question.text not in gap and followup.text not in gap
    for change in ({"thread_id": None}, {"sender_user_id": OWNER}, {"visibility_scope": "owner_private"},
                   {"forwarded": True}, {"is_bot": True}, {"is_deleted": True}, {"is_edited": True},
                   {"prompt_hidden": True}, {"created_at": (NOW - timedelta(hours=3)).isoformat()}):
        assert not cue(question.model_copy(update=change), followup)
    assert not cue(question, followup.model_copy(update={"reply_to_msg_id": 33}))
    assert not cue(question, row(4, "another topic", thread_id=42), followup)
    assert not cue(followup)


def test_only_local_human_messages_count_as_answers():
    dom = row(1, "Want to hear about the kiln?", assistant=True)
    other = [row(2, "hello", is_bot=True), row(3, "event", role="event"), row(4, "hello", thread_id=10),
             row(5, "hello", chat=FRIEND), row(6, "hello", visibility_scope="owner_private")]
    assert unanswered_opener(GROUP, "group", [dom, *other], "1")
    assert not unanswered_opener(GROUP, "group", [row(1, "hello"), *other], "1")  # unsent card anchor
    assert not unanswered_opener(GROUP, "group", [dom, *other], "99")  # out of window


@pytest.mark.parametrize("text", ["Hi", "What was the thing about screens?"])
def test_person_returning_after_a_dm_opener_can_resume_or_move_on(text):
    dom = row(1, "Want to hear a fun thing about screens?", assistant=True, chat=FRIEND)
    newest = row(2, text, chat=FRIEND)
    cue = conversation_cue(FRIEND, "friend_dm", [dom, newest], newest, NOW, work_open=False)
    assert "let it rest" in cue and "specific detail" in cue
    assert "still owe" not in cue and "screens" not in cue
    assert not conversation_cue(FRIEND, "friend_dm", [dom, newest], newest, NOW + timedelta(hours=3), work_open=False)


@pytest.mark.parametrize("status", ["queued", "running", "waiting_owner"])
async def test_chat_during_open_work_and_return_to_work_use_one_normal_turn_each(make_app, status):
    report = {"queued": "It's queued.", "running": "It's running.", "waiting_owner": "Waiting for you."}[status]
    replies = ["Save me one of those buns", report]
    app = make_app(contents=[json.dumps({"bubbles": [{"text": reply}]}) for reply in replies])
    await online(app, OWNER)
    task = await app.store.enqueue_desktop_task(OWNER, "Check the lamp")
    if status != "queued":
        await app.store.update_desktop_task(task, OWNER, ("queued",), status)
    before = await app.store.get_desktop_task(OWNER, task)
    await deliver(app, owner_message(app, 1, "I baked cardamom buns."))
    await deliver(app, owner_message(app, 6000, "What happened to the lamp task?"))
    chat, back = [request["messages"] for request in turn_requests(app)]
    assert chat[0] == back[0]
    for messages in (chat, back):
        tail = messages[1]["content"].split("</chat_window>")[1]
        assert "follow them without a status recap" in tail
        assert "Answer work questions from actual records" in tail
        assert "Check the lamp" in tail and status in tail
    assert "their message 1 and your message 5001" in back[1]["content"]
    assert sent_texts(app) == replies
    assert await app.store.get_desktop_task(OWNER, task) == before
    saved = await app.store.get_recent_chat_window(OWNER)
    assert [item.text for item in saved if item.role == "assistant"] == replies
