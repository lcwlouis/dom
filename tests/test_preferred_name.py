"""Set a preferred name. It is owner-only: the dashboard request runs at once, and in the owner's DM Dom's tool call
only files a confirm card that the owner's own tap performs."""

from __future__ import annotations

import json

import pytest
from aiogram.types import CallbackQuery, MessageOriginHiddenUser, User

from dom import preferred_name
from dom.preferred_name import SET_PREFERRED_NAME_TOOL, NameCards
from dom.telegram import handlers
from dom.tools import TurnCtx, enabled_tools
from test_traits import put
from test_web_auth import ORIGIN
from tghelpers import FRIEND, GROUP, OWNER, drain_dispatch, tg

JSON = {"Origin": ORIGIN, "Content-Type": "application/json"}


def ctx(app, scope="owner_dm", chat_id=OWNER, sender_id=OWNER) -> TurnCtx:
    return TurnCtx(scope, chat_id, sender_id, app.home, app.store, app.owner_id, app=app, reply_turn=True)


async def person(app, uid=7, handle="robin_x", name="Robin Example"):
    await app.store.resolve_person(uid, handle, name)


async def shown(app, uid=7) -> str:
    return (await app.store.people_names())[str(uid)]


def cards_sent(app) -> list[tuple[str, int, dict]]:
    """(text, message id, the buttons' callback data by label) of every confirm card sent to the owner."""
    found, number = [], 5000
    for call in app.bot.calls:
        if call[0] in ("send", "document", "rich"):
            number += 1
        if call[0] == "send" and call[1] == OWNER and (markup := call[3].get("reply_markup")) is not None:
            buttons = {b.text: b.callback_data for row in markup.inline_keyboard for b in row}
            if any((data or "").startswith(f"{preferred_name.CALLBACK}:") for data in buttons.values()):
                found.append((call[2], number, buttons))
    return found


async def tap(app, data, *, message_id, sender=OWNER, chat_id=OWNER):
    message = tg(chat_id=chat_id, sender=OWNER, msg_id=message_id)
    query = CallbackQuery(
        id="cb1", from_user=User(id=sender, is_bot=False, first_name="Fran"), chat_instance="ci", data=data, message=message,
    )
    await handlers.handle_callback(app, query)
    await drain_dispatch(app.dispatch)
    answers = [call[2] for call in app.bot.of("answer")]
    return answers[-1] if answers else None


async def name_card(app, name="Rob", user_id=7):
    filed = json.loads(await SET_PREFERRED_NAME_TOOL.handler({"name": name, "user_id": user_id}, ctx(app)))
    text, message_id, buttons = cards_sent(app)[-1]
    return filed, text, message_id, buttons


# ---- who may call it ------------------------------------------------------------------------


async def test_the_dashboard_write_needs_auth_a_same_origin_json_request(make_app, browser):
    body = {"person": 7, "name": "Rob"}
    async with browser(make_app()) as client:
        path = "/api/memory/preferred-name"
        assert (await client.post(path, json=body, headers={"Authorization": "", **JSON})).status_code == 403
        assert (await client.post(path, json=body)).status_code == 403
        assert (await client.post(path, json=body, headers={"Origin": "https://evil.example.org"})).status_code == 403


async def test_the_tool_is_offered_in_the_owner_dm_only(make_app):
    app = make_app()
    assert SET_PREFERRED_NAME_TOOL.name in {t.name for t in await enabled_tools(app, "owner_dm")}
    for scope in ("friend_dm", "group"):
        assert SET_PREFERRED_NAME_TOOL.name not in {t.name for t in await enabled_tools(app, scope)}


@pytest.mark.parametrize("make", [
    lambda app: ctx(app, scope="friend_dm", chat_id=FRIEND, sender_id=FRIEND),
    lambda app: ctx(app, scope="group", chat_id=GROUP, sender_id=OWNER),
    lambda app: ctx(app, sender_id=FRIEND),  # someone else in the owner's DM
])
async def test_outside_the_owners_dm_a_call_files_no_card(make_app, make):
    app = make_app()
    await person(app)
    assert (await SET_PREFERRED_NAME_TOOL.handler({"name": "Rob", "user_id": 7}, make(app))).startswith("error")
    assert cards_sent(app) == []
    assert await shown(app) == "Robin Example"


# ---- the confirm card -----------------------------------------------------------------------


async def test_a_tool_call_changes_nothing_and_files_a_card_naming_the_person_and_the_exact_name(make_app):
    app = make_app()
    await person(app)
    await person(app, OWNER, "owner_x", "Owner Example")
    filed, text, _, buttons = await name_card(app, " Rob ")
    assert text == "Set Robin Example's preferred name → “Rob”?\n(person 7)"
    assert set(buttons) == {"Set name", "Cancel"} and "don't say it is done" in filed["card"]
    mine = json.loads(await SET_PREFERRED_NAME_TOOL.handler({"name": "Boss"}, ctx(app)))
    assert f"Set your preferred name → “Boss”?\n(person {OWNER})" in mine["card"]
    assert await shown(app) == "Robin Example" and await shown(app, OWNER) == "Owner Example"


async def test_an_old_label_with_hidden_characters_is_shown_plainly_on_the_card(make_app):
    """Review #159: a Telegram display name saved before names were checked may hold direction or control characters
    that could hide whose name changes; the card drops them and keeps the person's ID on its own line."""
    app = make_app()
    await person(app, 7, "robin_x", "Ro\u202ebin\u0007 Example")
    _, text, _, _ = await name_card(app, "Rob")
    assert text == "Set Robin Example's preferred name → “Rob”?\n(person 7)"


async def test_only_the_owners_tap_on_that_card_sets_the_name_once(make_app):
    app = make_app()
    await person(app)
    _, _, message_id, buttons = await name_card(app)
    assert await shown(app) == "Robin Example"
    assert await tap(app, buttons["Set name"], message_id=message_id) == "Now called Rob."
    assert await shown(app) == "Rob"
    assert app.bot.of("markup")[-1][3].inline_keyboard[0][0].text == "✅ Now called Rob"
    # Single use: the same tap again (a double tap, a replay) is refused and changes nothing, even for a later name.
    await app.store.set_preferred_name(7, "Robin")
    assert "out of date" in await tap(app, buttons["Set name"], message_id=message_id)
    assert await shown(app) == "Robin"


@pytest.mark.parametrize("how", ["friend", "group", "other-message", "forged", "other-card-token", "cancel", "expired", "restart"])
async def test_no_other_tap_sets_it(make_app, how):
    app = make_app()
    await person(app)
    _, _, message_id, buttons = await name_card(app)
    yes = buttons["Set name"]
    if how == "friend":
        assert await tap(app, yes, message_id=message_id, sender=FRIEND, chat_id=FRIEND) is None  # not the owner: ignored
    elif how == "group":
        assert await tap(app, yes, message_id=message_id, chat_id=GROUP) == "not allowed"
    elif how == "other-message":  # the token copied onto another message
        assert "out of date" in await tap(app, yes, message_id=message_id + 1)
    elif how == "forged":
        assert "out of date" in await tap(app, f"{preferred_name.CALLBACK}:yes:{'A' * 22}", message_id=message_id)
    elif how == "other-card-token":  # a token from a card for another name can't confirm this one
        _, _, other_id, other = await name_card(app, "Bob")
        assert "out of date" in await tap(app, other["Set name"], message_id=message_id)  # live, on the wrong card
    elif how == "cancel":
        assert await tap(app, buttons["Cancel"], message_id=message_id) == "Cancelled"
        assert "out of date" in await tap(app, yes, message_id=message_id)  # gone with the cancel
    elif how == "expired":
        app.dispatch.now.advance(minutes=app.config.menu_card_minutes + 1)
        assert "expired" in await tap(app, yes, message_id=message_id)
    else:  # a restart forgets every card, so its buttons do nothing
        app.name_cards = NameCards(app)
        assert "out of date" in await tap(app, yes, message_id=message_id)
    assert await shown(app) == "Robin Example"


async def test_a_card_sets_only_the_name_it_names(make_app):
    app = make_app()
    await person(app)
    _, _, rob_id, rob = await name_card(app, "Rob")
    _, _, bob_id, bob = await name_card(app, "Bob")
    assert rob_id != bob_id
    assert "out of date" in await tap(app, bob["Set name"], message_id=rob_id)  # live, but on the other card's message
    assert await shown(app) == "Robin Example"
    await tap(app, bob["Set name"], message_id=bob_id)  # still good on its own card
    assert await shown(app) == "Bob"
    assert "out of date" in await tap(app, bob["Set name"], message_id=rob_id)  # not onto the other card's message
    assert await shown(app) == "Bob"


async def test_the_same_request_twice_files_one_card(make_app):
    app = make_app()
    await person(app)
    await name_card(app)
    again = json.loads(await SET_PREFERRED_NAME_TOOL.handler({"name": "  Rob", "user_id": 7}, ctx(app)))
    assert "already waiting" in again["card"] and len(cards_sent(app)) == 1


async def test_a_refused_request_files_no_card(make_app):
    app = make_app()
    await person(app)
    assert "doesn't know" in await SET_PREFERRED_NAME_TOOL.handler({"name": "Rob", "user_id": 99}, ctx(app))
    assert "Telegram user ID" in await SET_PREFERRED_NAME_TOOL.handler({"name": "Rob", "user_id": True}, ctx(app))
    assert "1 to 40" in await SET_PREFERRED_NAME_TOOL.handler({"name": "Ro{b}", "user_id": 7}, ctx(app))
    assert cards_sent(app) == []


async def test_a_card_for_a_person_who_is_gone_does_nothing_on_the_tap(make_app):
    app = make_app()
    await person(app)
    _, _, message_id, buttons = await name_card(app)
    app.store._conn.execute("DELETE FROM people_identities WHERE telegram_user_id = 7")
    assert "doesn't know" in await tap(app, buttons["Set name"], message_id=message_id)
    assert app.bot.of("markup")[-1][3].inline_keyboard[0][0].text == "Not done"


# ---- through the live reply turn ------------------------------------------------------------


async def reply_turn(app, *messages, call):
    import httpx

    from dom.llm import ChatClient
    from dom.presence import parse_habits
    from tghelpers import FINAL

    queue, tool_results = [call], []

    def handler(request):
        body = json.loads(request.content)
        tool_results.extend(m["content"] for m in body["messages"] if m.get("role") == "tool")
        reply = queue.pop(0) if queue else {"role": "assistant", "content": FINAL}
        return httpx.Response(200, json={"choices": [{"message": reply}]})

    app.client = ChatClient(app.config.models["chat"], None, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    await app.dispatch.presence.wake(OWNER, parse_habits(""))
    for number, kwargs in enumerate(messages, 5):
        await handlers.handle_message(app, tg(chat_id=OWNER, sender=OWNER, msg_id=number, **kwargs))
    await app.dispatch.tick()
    await drain_dispatch(app.dispatch)
    return tool_results


@pytest.mark.parametrize("asked", [
    {"text": "call Robin Rob from now on"},  # the owner's own words
    {"text": "call Robin Rob", "forward_origin": MessageOriginHiddenUser(type="hidden_user", date=0, sender_user_name="x")},
])
async def test_in_a_live_reply_turn_any_request_at_most_files_a_card(make_app, asked):
    app = make_app()
    await person(app)
    call = {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
        "name": "set_preferred_name", "arguments": json.dumps({"name": "Rob", "user_id": 7}),
    }}]}
    results = await reply_turn(app, asked, call=call)
    assert await shown(app) == "Robin Example"
    assert any("Sent the owner a card" in result for result in results)
    _, message_id, buttons = cards_sent(app)[-1]
    await tap(app, buttons["Set name"], message_id=message_id)
    assert await shown(app) == "Rob"


# ---- the dashboard's direct action ----------------------------------------------------------


async def test_a_preferred_name_changes_the_people_label_and_keeps_the_profile_path(make_app, browser):
    app = make_app()
    await person(app)
    put(app.home, "memory/people/7.md", "- Climbs {any}\n")
    async with browser(app) as client:
        before = {f["path"]: f["label"] for s in (await client.get("/api/memory")).json()["sections"] for f in s["files"]}
        assert before["memory/people/7.md"] == "Robin Example"
        reply = await client.post("/api/memory/preferred-name", json={"person": 7, "name": "  Rob  "}, headers=JSON)
        assert reply.status_code == 200 and reply.json()["name"] == "Rob"
        after = {f["path"]: f["label"] for s in (await client.get("/api/memory")).json()["sections"] for f in s["files"]}
    assert after["memory/people/7.md"] == "Rob"
    row = app.store._conn.execute("SELECT preferred_name, display_name, profile_path FROM people_identities WHERE telegram_user_id = 7").fetchone()
    assert tuple(row) == ("Rob", "Robin Example", "memory/people/7.md")
    await app.store.resolve_person(7, "robin_x", "Robin Changed")  # a later message from them keeps the name they were given
    assert await shown(app) == "Rob"


async def test_a_preferred_name_is_kept_in_one_spelling(make_app, browser):
    app = make_app()
    await person(app)
    async with browser(app) as client:
        reply = await client.post("/api/memory/preferred-name", json={"person": 7, "name": "Zoë"}, headers=JSON)
    assert reply.json()["name"] == "Zoë" == await shown(app)  # typed as e + combining diaeresis, saved as one character


async def test_a_preferred_name_shows_on_entity_chips(make_app, browser):
    app = make_app()
    await person(app)
    put(app.home, "memory/places/the-gym.md", "- Robin climbs here {any} {entities person:7|place:the-gym}\n")
    async with browser(app) as client:
        await client.post("/api/memory/preferred-name", json={"person": 7, "name": "Rob"}, headers=JSON)
        opened = (await client.get("/api/memory/file", params={"file": "memory/places/the-gym.md"})).json()
    assert opened["entities"]["person:7"] == "Rob"


@pytest.mark.parametrize("name", ["", "   ", "x" * 41, "Ro{b}", "<b>Rob</b>", "Rob\nTwo"])
async def test_a_bad_preferred_name_is_refused(make_app, browser, name):
    app = make_app()
    await person(app)
    async with browser(app) as client:
        assert (await client.post("/api/memory/preferred-name", json={"person": 7, "name": name}, headers=JSON)).status_code == 422
    assert await shown(app) == "Robin Example"


async def test_an_unknown_person_has_no_preferred_name_to_set(make_app, browser):
    async with browser(make_app()) as client:
        assert (await client.post("/api/memory/preferred-name", json={"person": 99, "name": "Rob"}, headers=JSON)).status_code == 404


async def test_the_owner_names_the_person_and_dom_finds_them_or_asks(make_app):
    """Dev check, 2026-12-01: in the owner's DM Dom doesn't see other people's user IDs, so the tool takes the person
    as the owner named them. One match files the card; none or several come back as an error telling Dom to ask."""
    app = make_app()
    await person(app)  # 7, robin_x, "Robin Example"
    await person(app, 8, "sam_y", "Sam Example")
    for who in ("Robin", "robin example", "\u0040robin_x", "ROBIN_X"):
        filed = json.loads(await SET_PREFERRED_NAME_TOOL.handler({"name": "Rob", "person": who}, ctx(app)))
        assert "Set Robin Example's preferred name → “Rob”?\n(person 7)" in filed["card"], who
    unknown = await SET_PREFERRED_NAME_TOOL.handler({"name": "Rob", "person": "Robyn"}, ctx(app))
    assert unknown.startswith("error:") and "don't know anyone called 'Robyn'" in unknown and "ask" in unknown
    both = await SET_PREFERRED_NAME_TOOL.handler({"name": "Ex", "person": "Example"}, ctx(app))
    assert both.startswith("error:") and "user_id 7" in both and "user_id 8" in both and "Ask the owner which" in both
    assert await shown(app) == "Robin Example"  # nothing changed in any of them


async def test_the_owners_capability_sheet_says_how_a_name_changes(make_app):
    """Dev check, 2026-12-01: asked "call me Lou", Dom answered "Lou it is" with the tool on offer: nothing said that a
    reply alone changes no name. The owner DM's sheet says so; other chats' sheets don't carry it."""
    from dom import capabilities
    from dom.tools import enabled_tools

    app = make_app()
    owner = await capabilities.sheet(app, "owner_dm", await enabled_tools(app, "owner_dm"))
    assert "set_preferred_name is the only way the name changes" in owner
    group = await capabilities.sheet(app, "group", await enabled_tools(app, "group"))
    assert "set_preferred_name" not in group
    assert "call me Lou" in SET_PREFERRED_NAME_TOOL.description


@pytest.mark.parametrize("text", [
    "call me Lou", "call me louie instead", "ok call me Louie", "call Robin Rob from now on",
    "No I mean call Robin as Rob moving forward lol", "my name is Sam now", "please call me Boss",
])
def test_a_plain_name_change_request_is_recognised(text):
    assert preferred_name.asks_for_a_name(text)


@pytest.mark.parametrize("text", [
    "call me later", "call me when you're free", "call me back", "can you call me tomorrow", "call mom",
    "i'll call you", "call it a day", "what should I call my dog",
])
def test_ordinary_talk_of_calling_is_not_a_name_change(text):
    assert not preferred_name.asks_for_a_name(text)
