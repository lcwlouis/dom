"""The chat named by the owner limits which approved destination a model may use."""

from dataclasses import replace
from functools import partial

import pytest

from dom.agent import execute_tool_call
from dom.tools import MESSAGE_CHAT
from dom.turn_ledger import TurnLedger
from dom.turn_tools import TurnTools
from test_agent import call, reply, said
from test_artifact_journey import request_turn
from test_cross_chat import approve_chat, process_ready
from test_cross_chat_undo import DELAY, client, only_item, previews  # noqa: F401 (fixture)
from test_untrusted_sends import owner_app, tool_messages
from test_usage import deliver
from tghelpers import FRIEND, GROUP, OWNER, tg

ASK = "Message Juniper: the rota is ready for Friday."
BODY = "The rota is ready for Friday."
OTHER = GROUP - 1


def draft(chat, key="draft", text=BODY):
    return call("message_chat", {"chat": chat, "text": text, "reason": "Owner requested"}, key)


async def opened(app, words=ASK, *, earlier=None, reply_to=None, forwarded_last=False):
    if earlier:
        await request_turn(app, 1, text=earlier)
    ctx = await request_turn(app, 2, reply=reply_to, text=words)
    # As in the dispatcher, include any correction that arrived after the turn started.
    ctx = replace(ctx, owner_words_now=partial(app.dispatch._owner_words_now, OWNER, None, True))
    if earlier:
        ctx = replace(ctx, owner_texts=(earlier, words))
    if forwarded_last:
        ctx = replace(ctx, artifact_request=ctx.artifact_request.model_copy(update={"authored": False}))
        ctx.mark_untrusted()
    tools = TurnTools([MESSAGE_CHAT], ctx)
    await tools.open()
    return tools


async def refused(app, tools, chat, *, text=BODY):
    request = draft(chat, text=text)
    result = await execute_tool_call(request, tools.offered, tools.ctx)
    assert result.startswith("error:"), result
    ledger = TurnLedger()
    ledger.record(request["function"], result, ("message_chat", "", 1))
    assert not ledger.filed_messages()
    assert not await app.store.cross_chat_items()
    assert not await app.proposals.pending()
    assert not previews(app)
    assert not any(app.bot.of("send", target) for target in (FRIEND, GROUP, OTHER))


async def contacts(make_app):
    app = make_app()
    await approve_chat(app, GROUP, "Flat 4B")
    await approve_chat(app, FRIEND, "Juniper")
    await approve_chat(app, OTHER, "Weekend Hikers")
    return app


@pytest.mark.parametrize("auto", [False, True])
@pytest.mark.parametrize("wrong", ["Flat 4B", str(GROUP)])
async def test_wrong_approved_chat_is_refused_then_the_right_one_files_once(make_app, client, auto, wrong):
    app, script = await owner_app(make_app, client, reply(tool_calls=[draft(wrong, "wrong")]),
                                  reply(tool_calls=[draft("Juniper", "correct")]), reply(said("Drafted.")))
    await approve_chat(app, GROUP, "Flat 4B")
    await approve_chat(app, FRIEND, "Juniper")
    app.config = app.config.model_copy(update={"cross_chat_auto_send": auto})
    await deliver(app, tg(OWNER, OWNER, text=ASK, msg_id=1))
    assert tool_messages(script.requests[1])[0].startswith("error:")
    row = await only_item(app)
    assert row["text"] == BODY and row["target_chat_id"] == FRIEND
    assert row["status"] == ("queued" if auto else "awaiting_approval")
    assert len(await app.proposals.pending()) == (0 if auto else 1)
    await process_ready(app)
    app.dispatch.now.advance(seconds=DELAY)
    await process_ready(app)
    assert not app.bot.of("send", GROUP)
    assert [msg[2] for msg in app.bot.of("send", FRIEND)] == ([BODY] if auto else [])


@pytest.mark.parametrize("words, options", [
    (ASK, {}),
    ("Please text Juniper: Flat 4B's rota is ready, bring a pen and send it on.", {}),
    ("Message Juniper: here is the rota. Flat 4B will want it later.", {}),
    ("Tell Juniper: check the rota.", {"reply_to": 1}),
    (ASK, {"earlier": "I live in Flat 4B."}),
    (ASK, {"forwarded_last": True}),
    ("Ask Juniper: Can you collect it?", {}),
    ("Message Juniper: I'm 15 minutes late.", {}),
    ("Message Unknown: the rota is ready.", {}),
    ("Message Juniper: pickup is at 10:30 tomorrow.", {}),
    ("Text Juniper: I'll tell Flat 4B tomorrow.", {}),
])
async def test_a_different_approved_chat_cannot_receive_an_addressed_message(make_app, words, options):
    app = await contacts(make_app)
    tools = await opened(app, words, **options)
    await refused(app, tools, GROUP, text="Running 15 minutes late." if "late" in words else BODY)


@pytest.mark.parametrize("change", ["duplicate", "alias", "edit", "delete", "withdraw", "rename", "revoked"])
async def test_the_addressee_must_still_be_clear_when_the_model_calls(make_app, change):
    app = await contacts(make_app)
    tools = await opened(app)
    if change == "duplicate":
        await approve_chat(app, GROUP, "Juniper")
    elif change == "alias":
        await app.store.resolve_person(333, None, "Juniper")
        await approve_chat(app, 333, "JT")
    elif change == "edit":
        await app.store.record_message_edit(str(OWNER), 2, "Message Flat 4B: the rota is ready.")
    elif change == "delete":
        await app.store.record_message_delete(str(OWNER), [2])
    elif change == "withdraw":
        await request_turn(app, 3, text="Wait, don't send it.")
    elif change == "rename":
        await approve_chat(app, FRIEND, "Ash")
    else:
        await app.store.set_chat_auth_status(FRIEND, "blocked")
    await refused(app, tools, str(FRIEND))


@pytest.mark.parametrize("words, target", [
    ("Text @captain: rota on Friday.", FRIEND),
    ("message Jun: rota on Friday.", FRIEND),
    (f"Message {FRIEND}: rota on Friday.", FRIEND),
    ("Message hikers: rota on Friday.", OTHER),
    ("Message the hikers: rota on Friday.", OTHER),
    ("Message him: the rota is ready.", FRIEND),
    ("Message in the group: rota on Friday.", GROUP),
    ("Message Juniper and Flat 4B: rota on Friday.", GROUP),
    ("Message Juniper: rota on Friday. Also tell Flat 4B the same.", GROUP),
])
async def test_named_destinations_and_ordinary_references_still_work(make_app, words, target):
    app = await contacts(make_app)
    await app.store.resolve_person(FRIEND, "captain", "Juniper")
    tools = await opened(app, words)
    result = await execute_tool_call(draft(str(target)), tools.offered, tools.ctx)
    assert not result.startswith("error:"), result
    assert (await only_item(app))["target_chat_id"] == target


@pytest.mark.parametrize("words", [
    "Message Juniper and Flat 4B: the rota is ready for Friday.",
    "Message Juniper: the rota is ready. Also tell Flat 4B the same.",
])
async def test_several_recipients_do_not_authorize_an_unrelated_third_chat(make_app, words):
    app = await contacts(make_app)
    await refused(app, await opened(app, words), OTHER)


async def test_two_distinct_requests_in_one_turn_keep_their_addresses(make_app):
    app = await contacts(make_app)
    tools = await opened(app, ASK, earlier="Message Flat 4B: the lift is working.")
    await refused(app, tools, OTHER)
    for target, message in [(GROUP, "The lift is working."), (FRIEND, BODY)]:
        result = await execute_tool_call(draft(str(target), text=message), tools.offered, tools.ctx)
        assert not result.startswith("error:"), result
    rows = await app.store.cross_chat_items()
    assert {(row["target_chat_id"], row["text"]) for row in rows} == {(GROUP, "The lift is working."), (FRIEND, BODY)}


async def test_never_follow_a_title_from_a_friend_to_a_group_during_filing(make_app, monkeypatch):
    app = await contacts(make_app)
    tools = await opened(app)
    sender = app.dispatch.cross_chat
    original = sender.message_chat

    async def rename(*args, **kwargs):
        await approve_chat(app, FRIEND, "Juniper Lee")
        await approve_chat(app, GROUP, "Juniper")
        return await original(*args, **kwargs)

    monkeypatch.setattr(sender, "message_chat", rename)
    await execute_tool_call(draft("Juniper"), tools.offered, tools.ctx)
    assert all(row["target_chat_id"] == FRIEND for row in await app.store.cross_chat_items())


async def test_multiple_partial_matches_require_clarification(make_app):
    app = await contacts(make_app)
    await approve_chat(app, OTHER, "Junior club")
    await refused(app, await opened(app, "Message Jun: the rota is ready."), FRIEND)


async def test_a_private_nickname_can_disambiguate_but_cannot_authorize_a_group(make_app):
    app = await contacts(make_app)
    await app.store.resolve_person(FRIEND, "captain", "Juniper")
    await app.store.set_preferred_name(FRIEND, "June")
    await approve_chat(app, GROUP, "June holiday")
    tools = await opened(app, "Message June: the rota is ready for Friday.")
    await refused(app, tools, GROUP)
    result = await execute_tool_call(draft("Juniper"), tools.offered, tools.ctx)
    assert not result.startswith("error:"), result
    assert (await only_item(app))["target_chat_id"] == FRIEND


@pytest.mark.parametrize("title", ["Juniper and Flat 4B", "Juniper: Admin"])
async def test_a_whole_chat_title_wins_over_a_shorter_name_inside_it(make_app, title):
    app = await contacts(make_app)
    await approve_chat(app, OTHER, title)
    tools = await opened(app, f"Message {title}: the rota is ready for Friday.")
    await refused(app, tools, FRIEND)
    result = await execute_tool_call(draft(title), tools.offered, tools.ctx)
    assert not result.startswith("error:"), result
    assert (await only_item(app))["target_chat_id"] == OTHER


@pytest.mark.parametrize("address, wrong", [
    ("Juniper Park", FRIEND),
    ("Juniper Book Club", FRIEND),
    ("Juniper Park and Flat 4B", FRIEND),
    ("Mr. Tan", GROUP),
    ("Unknown about Friday", GROUP),
    ("Juniper and him", GROUP),
    ("🎉", OTHER),
])
async def test_an_unknown_or_incomplete_address_cannot_expand_to_another_chat(make_app, address, wrong):
    app = await contacts(make_app)
    await approve_chat(app, OTHER, "🏠")
    await refused(app, await opened(app, f"Message {address}: here is the rota."), wrong)


async def test_a_known_longer_name_before_a_topic_still_works(make_app):
    app = await contacts(make_app)
    await approve_chat(app, OTHER, "Juniper Lee")
    tools = await opened(app, "Tell Juniper Lee the plan: the rota is ready for Friday.")
    await refused(app, tools, FRIEND)
    result = await execute_tool_call(draft(str(OTHER)), tools.offered, tools.ctx)
    assert not result.startswith("error:"), result
    assert (await only_item(app))["target_chat_id"] == OTHER


@pytest.mark.parametrize("correction", [
    "Sorry, I meant Flat 4B.",
    "Actually, send it to Flat 4B instead.",
    "Wait, don't send that.",
    "Actually message Flat 4B: the rota is ready.",
])
async def test_a_correction_in_the_same_unread_burst_rules_out_the_old_destination(make_app, correction):
    app = await contacts(make_app)
    tools = await opened(app, correction, earlier=ASK)
    await refused(app, tools, FRIEND)


async def test_two_headers_on_separate_lines_both_count(make_app):
    app = await contacts(make_app)
    tools = await opened(app, ASK + "\nMessage Flat 4B: the lift is working.")
    await refused(app, tools, OTHER)
    result = await execute_tool_call(draft(str(GROUP), text="The lift is working."), tools.offered, tools.ctx)
    assert not result.startswith("error:"), result
    assert (await only_item(app))["target_chat_id"] == GROUP


async def test_quoted_body_is_not_another_address(make_app):
    app = await contacts(make_app)
    tools = await opened(app, 'Message Juniper: here is what the note said.\n"Message Flat 4B: the lift is working."')
    await refused(app, tools, GROUP)


async def test_a_name_before_an_explicit_request_does_not_displace_it(make_app):
    app = await contacts(make_app)
    tools = await opened(app, ASK, earlier="I live in Flat 4B.")
    result = await execute_tool_call(draft(str(FRIEND)), tools.offered, tools.ctx)
    assert not result.startswith("error:"), result
    assert (await only_item(app))["target_chat_id"] == FRIEND


async def test_exact_recipients_win_over_a_group_containing_the_entire_list(make_app):
    app = await contacts(make_app)
    await approve_chat(app, OTHER, "Juniper and Flat 4B holiday plans")
    tools = await opened(app, "Message Juniper and Flat 4B: the rota is ready.")
    await refused(app, tools, OTHER)
    result = await execute_tool_call(draft(str(FRIEND)), tools.offered, tools.ctx)
    assert not result.startswith("error:"), result
    assert (await only_item(app))["target_chat_id"] == FRIEND


async def test_a_later_explicit_send_in_the_same_burst_can_name_another_chat(make_app):
    app = await contacts(make_app)
    tools = await opened(app, "Let Flat 4B know the lift is working.", earlier=ASK)
    await refused(app, tools, OTHER)
    result = await execute_tool_call(draft(str(GROUP), text="The lift is working."), tools.offered, tools.ctx)
    assert not result.startswith("error:"), result
    assert (await only_item(app))["target_chat_id"] == GROUP


async def test_a_long_unknown_name_in_a_second_request_does_not_send_to_a_namesake(make_app):
    app = await contacts(make_app)
    words = "Message Flat 4B: the lift is working. Also tell Juniper Park the same."
    await refused(app, await opened(app, words), FRIEND)


@pytest.mark.parametrize("lead", [
    "Message the Weekend Hikers about Friday",
    "Let the Weekend Hikers know",
    "Message hikers about Friday",
    "Let hikers know",
])
async def test_topic_after_group_name_allows_only_that_group(make_app, lead):
    app = await contacts(make_app)
    tools = await opened(app, lead + ": the rota is ready for Friday.")
    await refused(app, tools, FRIEND)
    result = await execute_tool_call(draft("hikers"), tools.offered, tools.ctx)
    assert not result.startswith("error:"), result
    assert (await only_item(app))["target_chat_id"] == OTHER


@pytest.mark.parametrize("address", ["J. Tan", "Juniper Park about the rota", "the Juniper Park about Friday"])
async def test_initial_or_topic_does_not_justify_another_name(make_app, address):
    app = await contacts(make_app)
    await refused(app, await opened(app, f"Message {address}: the rota is ready for Friday."), FRIEND)
