"""Local-only chat lookups and mixed status/edit fallbacks stay safe without Jev."""

import httpx
import pytest

from dom import intent
from dom.desktop import revisions
from dom.models import StoredMessage
from dom.store import UnreadText
from dom.telegram.handlers import handle_message
from test_agent import Script, call, reply, said
from test_desktop_worker import task_row, wait_task, worker_for
from test_mid_build_revision import running
from test_turn_effects import owner_message, sent_texts
from test_usage import chat, deliver, online
from tghelpers import OWNER, drain_dispatch, tg


@pytest.mark.parametrize("text", [
    "Hey, look up dinner in our chat",
    "actually look up dinner in our chat",
    "Actually, could you look up dinner in our chat?",
    "Hey Dom, check our messages for the gate code",
    "Search our chat for my parcel number",
    "Please look up the packing note in our messages",
    "Look up dinner in our chat, not online",
    "Look up dinner in our chat. Don't search online.",
    "Look up dinner in our chat and don't search online",
])
def test_direct_local_chat_lookups_never_force_web_search(text):
    unread = [UnreadText(text, True)]
    assert intent.direct_chat_search(unread)
    assert intent.local_only_lookup(unread)
    assert intent.regex_intent(unread, None, False).support == "history"
    assert intent.required_lookup(unread, {"search", "web_search"}) is None


@pytest.mark.parametrize("text", [
    "Find the address from our earlier thread",
    "Look up the place we talked about",
    "Search for the recipe I sent you",
    "Hey, check back in our thread for the wifi password",
    "Look up dinner in here",
    "Dig through our convo for the booking code",
    "First, unrelated thing. Look up dinner in our chat",
])
def test_paraphrased_local_lookups_withhold_web_search(text):
    unread = [UnreadText(text, True)]
    assert intent.local_only_lookup(unread)
    assert intent.required_lookup(unread, {"search", "web_search"}) is None


@pytest.mark.parametrize("parts", [
    [("Hey", True), ("look up dinner in our chat", True)],
    [("look up dinner", True), ("in our chat", True)],
    [("in our chat history", True), ("actually look up dinner", True)],
    [("Search our chat for dinner", True), ("actually look it up", True)],
    [("Don't search online", True), ("look up dinner in our chat", True)],
    [("forwarded message", False), ("look up dinner in our chat", True)],
])
def test_multi_message_local_lookups_stay_private(parts):
    unread = [UnreadText(text, authored) for text, authored in parts]
    assert intent.local_only_lookup(unread)
    assert intent.required_lookup(unread, {"search", "web_search"}) is None


def test_forwarded_only_chat_lookup_is_ignored():
    unread = [UnreadText("Hey, look up dinner in our chat", False)]
    assert not intent.direct_chat_search(unread)
    assert not intent.local_only_lookup(unread)
    assert intent.regex_intent(unread, None, False).support is None
    assert intent.required_lookup(unread, {"search", "web_search"}) is None


@pytest.mark.parametrize("text", [
    "Search online for pasta places",
    "Search the web for ferry times",
    "Look up the museum hours online",
    "Check online if it's open",
    "Look up dinner in our chat, then search online for the hours",
    "Look up dinner in our chat and search online for the hours",
    "Look up dinner in our chat. Actually, search the web for it.",
])
def test_explicit_web_requests_remain_available(text):
    unread = [UnreadText(text, True)]
    assert not intent.local_only_lookup(unread)
    assert not intent.direct_chat_search(unread)
    lookup = intent.required_lookup(unread, {"search", "web_search"})
    assert lookup is not None and lookup[0] == "web_search"


def test_ambiguous_non_local_lookup_does_not_hide_web_search():
    unread = [UnreadText("Look up lunch places", True)]
    assert not intent.local_only_lookup(unread)
    assert not intent.direct_chat_search(unread)


@pytest.mark.parametrize("text", [
    "Don't search our chat for my parcel number",
    "She said search our chat for that",
    "She said, look up dinner",
    "Don't search online for dinner",
    "Don't search online, look up dinner",
    "What was my parcel number?",
    "Can you suggest somewhere for dinner?",
])
def test_negated_reported_or_casual_text_never_forces_lookup(text):
    unread = [UnreadText(text, True)]
    assert not intent.direct_chat_search(unread)
    assert intent.regex_intent(unread, None, False).support is None
    assert intent.required_lookup(unread, {"search", "web_search"}) is None


@pytest.mark.parametrize("text", [
    "Hey, look up dinner in our chat",
    "actually look up dinner in our chat",
    "Look up the place we talked about",
])
async def test_dispatch_hides_web_search_before_jev_for_local_lookup(make_app, text):
    app = make_app()
    app.search_client = object()  # web_search would otherwise be offered
    await online(app, OWNER)
    app.dispatch.jev = None
    await app.store.record_new_message(StoredMessage(
        chat_id=str(OWNER), msg_id=1, text="dinner is at Pasta Bar", visibility_scope=f"chat:{OWNER}",
        created_at=app.dispatch.now().isoformat(),
    ))
    script = Script(
        reply(tool_calls=[call("search", {"query": "dinner"})]),
        reply(said("I checked our chat and found Pasta Bar.")),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as http:
        app.client = chat(http, app)
        await deliver(app, tg(OWNER, OWNER, text=text, msg_id=2))
    first_tools = {tool["function"]["name"] for tool in script.requests[0]["tools"]}
    assert "web_search" not in first_tools
    assert "search" in first_tools


async def test_dispatch_hides_web_search_for_multi_message_local_lookup(make_app):
    app = make_app()
    app.search_client = object()
    await online(app, OWNER)
    app.dispatch.jev = None
    await handle_message(app, owner_message(app, 1, "look up dinner"))
    await handle_message(app, owner_message(app, 2, "in our chat"))
    script = Script(
        reply(tool_calls=[call("search", {"query": "dinner"})]),
        reply(said("I didn't find anything about dinner in our chat.")),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as http:
        app.client = chat(http, app)
        await drain_dispatch(app.dispatch)
    first_tools = {tool["function"]["name"] for tool in script.requests[0]["tools"]}
    assert "web_search" not in first_tools
    assert "search" in first_tools


async def test_dispatch_keeps_web_search_for_explicit_web_request(make_app):
    app = make_app()
    app.search_client = object()
    await online(app, OWNER)
    app.dispatch.jev = None
    script = Script(
        reply(tool_calls=[call("web_search", {"query": "pasta places"})]),
        reply(said("Search failed right now.")),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(script)) as http:
        app.client = chat(http, app)
        await deliver(app, tg(OWNER, OWNER, text="Search online for pasta places", msg_id=1))
    first_tools = {tool["function"]["name"] for tool in script.requests[0]["tools"]}
    assert "web_search" in first_tools


@pytest.mark.parametrize("text", [
    "Hey, is the build done? And update the footer",
    "Is the build done? Can you update the footer?",
    "Hey Dom, how’s the build going? Also, can you replace the footer?",
    "Is the draft ready yet? And make the headings bold while you're at it",
    "Are you done with the task? Could you change its heading?",
])
def test_mixed_edit_matches_polite_and_prefixed_variants(text):
    assert revisions.MIXED_EDIT.match(text.strip())


@pytest.mark.parametrize("text", [
    "Is the build done?",
    "How's the build going?",
    "Is the weather nice? Can you update the footer?",
    "Is the build done? Please don't update the footer.",
    "Is the build done? What if we update the footer?",
    "Is the build done? I think we should talk about lunch.",
    "Actually, change the heading to indigo.",
    "Have you finished reading that article? Update me later",
])
def test_mixed_edit_rejects_false_positives(text):
    assert not revisions.MIXED_EDIT.match(text.strip())


@pytest.mark.parametrize("text", [
    "Hey, is the build done? And update the footer",
    "Is the build done? Can you update the footer?",
])
async def test_dispatch_mixed_edit_fallback_protects_active_task(make_app, text):
    app = make_app()
    worker, task, _ = await running(app)
    app.dispatch.jev = None
    before = await task_row(app, task)
    app.client.replies = iter([
        {"content": '{"bubbles":[{"text":"Still running. Send the task ID and change separately."}]}'},
    ])
    try:
        await handle_message(app, owner_message(app, 1, text))
        await drain_dispatch(app.dispatch)
        reply_text = sent_texts(app)[-1]
        assert "running" in reply_text.lower()
        assert await task_row(app, task) == before
        assert not any(tools for _, tools, _ in app.client.requests[2:])
    finally:
        await worker.close()
