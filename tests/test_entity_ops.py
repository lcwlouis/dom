"""Set a preferred name; rename a place, project or goal note. Both are owner-only: the dashboard request runs at once,
and in the owner's DM Dom's tool call only files a confirm card that the owner's own tap performs."""

from __future__ import annotations

import io
import json
import os
import threading

import pytest
from aiogram.types import CallbackQuery, MessageOriginHiddenUser, User
from PIL import Image

from dom import entity_ops, global_search, home as home_module, memory_edit, notes
from dom.entity_ops import RENAME_NOTE_TOOL, SET_PREFERRED_NAME_TOOL
from dom.home import Home, RenameRefused
from dom.place_photos import slugify
from dom.telegram import handlers
from dom.tools import TurnCtx, enabled_tools
from test_traits import put
from test_web_auth import ORIGIN
from tghelpers import FRIEND, GROUP, OWNER, drain_dispatch, tg

JSON = {"Origin": ORIGIN, "Content-Type": "application/json"}
TAGGED = "- Climbing gym with a blue door {chat -1001} {entities place:the-gym|person:7}\n- Open late {any}\n- Mine alone\n"


def photo() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (64, 48), (10, 120, 40)).save(out, "PNG")
    return out.getvalue()


def ctx(app, scope="owner_dm", chat_id=OWNER, sender_id=OWNER) -> TurnCtx:
    return TurnCtx(scope, chat_id, sender_id, app.home, app.store, app.owner_id, app=app, reply_turn=True)


async def person(app, uid=7, handle="robin_x", name="Robin Example"):
    await app.store.resolve_person(uid, handle, name)


async def rename(client, kind="place", key="the-gym", name="Climbing Wall"):
    return await client.post("/api/memory/rename", json={"kind": kind, "key": key, "name": name}, headers=JSON)


def seed(app):
    put(app.home, "memory/places/the-gym.md", TAGGED)
    put(app.home, "memory/places/the-gym.former.md", "- Old line [former 2026-01-01: replaced]\n")
    put(app.home, "memory/people/7.md", "- Climbs on Thursdays {chat -1001} {entities place:the-gym|person:7}\n")
    put(app.home, "memory/people/7.former.md", "- Used to climb {entities place:the-gym} [former 2026-02-01: replaced]\n")
    put(app.home, "memory/chats/-1001.md", "- Group went climbing {entities place:the-gym|project:the-gym}\n")
    put(app.home, "memory/WORLD.md", "## Routine\n- Thursday evening: usually gym {entities place:the-gym}\n")
    put(app.home, "memory/projects/the-gym.md", "- A project that shares the name {any}\n")  # another kind: untouched


def files(app) -> dict[str, bytes]:
    root = app.home.root
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file() and "memory" in p.parts}


def cards_sent(app) -> list[tuple[str, int, dict]]:
    """(text, message id, the buttons' callback data by label) of every confirm card sent to the owner."""
    found, number = [], 5000
    for call in app.bot.calls:
        if call[0] in ("send", "document", "rich"):
            number += 1
        if call[0] == "send" and call[1] == OWNER and (markup := call[3].get("reply_markup")) is not None:
            buttons = {b.text: b.callback_data for row in markup.inline_keyboard for b in row}
            if any((data or "").startswith(f"{entity_ops.CALLBACK}:") for data in buttons.values()):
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


async def rename_card(app, note="the gym", new="Climbing Wall"):
    filed = json.loads(await RENAME_NOTE_TOOL.handler({"kind": "place", "note": note, "new_name": new}, ctx(app)))
    text, message_id, buttons = cards_sent(app)[-1]
    return filed, text, message_id, buttons


# ---- who may call them ----------------------------------------------------------------------


@pytest.mark.parametrize(("path", "body"), [
    ("/api/memory/preferred-name", {"person": 7, "name": "Rob"}),
    ("/api/memory/rename", {"kind": "place", "key": "the-gym", "name": "Wall"}),
])
async def test_every_dashboard_write_needs_auth_a_same_origin_json_request(make_app, browser, path, body):
    async with browser(make_app()) as client:
        assert (await client.post(path, json=body, headers={"Authorization": "", **JSON})).status_code == 403
        assert (await client.post(path, json=body)).status_code == 403
        assert (await client.post(path, json=body, headers={"Origin": "https://evil.example.org"})).status_code == 403


async def test_the_tools_are_offered_in_the_owner_dm_only(make_app):
    app = make_app()
    assert {SET_PREFERRED_NAME_TOOL.name, RENAME_NOTE_TOOL.name} <= {t.name for t in await enabled_tools(app, "owner_dm")}
    for scope in ("friend_dm", "group"):
        assert not {SET_PREFERRED_NAME_TOOL.name, RENAME_NOTE_TOOL.name} & {t.name for t in await enabled_tools(app, scope)}


async def test_a_tool_call_changes_nothing_and_files_a_card_naming_action_target_and_value(make_app):
    app = make_app()
    seed(app)
    await person(app)
    await person(app, OWNER, "owner_x", "Owner Example")
    before = files(app)
    filed, text, _, buttons = await rename_card(app)
    assert text.startswith("Rename place “the gym” → “climbing wall”?")
    assert "memory/places/the-gym.md → memory/places/climbing-wall.md" in text
    assert set(buttons) == {"Rename", "Cancel"} and "don't say it is done" in filed["card"]
    named = json.loads(await SET_PREFERRED_NAME_TOOL.handler({"name": " Rob ", "user_id": 7}, ctx(app)))
    assert "Set Robin Example's preferred name → “Rob”? (person 7)" in named["card"]
    assert cards_sent(app)[-1][0] == "Set Robin Example's preferred name → “Rob”? (person 7)"
    mine = json.loads(await SET_PREFERRED_NAME_TOOL.handler({"name": "Boss"}, ctx(app)))
    assert f"Set your preferred name → “Boss”? (person {OWNER})" in mine["card"]
    assert files(app) == before and app.home.entity_aliases() == {}
    assert (await app.store.people_names())["7"] == "Robin Example"


async def test_only_the_owners_tap_on_that_card_performs_it_once(make_app):
    app = make_app()
    seed(app)
    _, _, message_id, buttons = await rename_card(app)
    assert "Renamed the place the gym to climbing wall" in await tap(app, buttons["Rename"], message_id=message_id)
    assert (app.home.root / "memory/places/climbing-wall.md").read_text() == TAGGED.replace("place:the-gym", "place:climbing-wall")
    assert app.bot.of("markup")[-1][3].inline_keyboard[0][0].text == "✅ Renamed to climbing wall"
    # Single use: the same tap again (a double tap, a replay) is refused and changes nothing.
    assert "out of date" in await tap(app, buttons["Rename"], message_id=message_id)
    assert app.home.entity_aliases() == {"place:the-gym": "place:climbing-wall"}


async def test_a_preferred_name_card_sets_the_name_on_the_owners_tap(make_app):
    app = make_app()
    await person(app)
    await SET_PREFERRED_NAME_TOOL.handler({"name": "Rob", "user_id": 7}, ctx(app))
    _, message_id, buttons = cards_sent(app)[-1]
    assert (await app.store.people_names())["7"] == "Robin Example"
    assert await tap(app, buttons["Set name"], message_id=message_id) == "Now called Rob."
    assert (await app.store.people_names())["7"] == "Rob"


@pytest.mark.parametrize("how", ["friend", "group", "other-message", "forged", "other-card-token", "cancel", "expired"])
async def test_no_other_tap_performs_it(make_app, how):
    app = make_app()
    seed(app)
    _, _, message_id, buttons = await rename_card(app)
    yes = buttons["Rename"]
    if how == "friend":
        await tap(app, yes, message_id=message_id, sender=FRIEND, chat_id=FRIEND)
    elif how == "group":
        await tap(app, yes, message_id=message_id, chat_id=GROUP)
    elif how == "other-message":  # the token copied onto another message
        await tap(app, yes, message_id=message_id + 1)
    elif how == "forged":
        await tap(app, f"{entity_ops.CALLBACK}:yes:{'A' * 22}", message_id=message_id)
    elif how == "other-card-token":  # a token from a card for another value can't confirm this one
        _, _, other_id, other = await rename_card(app, new="Boulder Room")
        await tap(app, other["Cancel"], message_id=other_id)
        await tap(app, other["Rename"], message_id=message_id)
    elif how == "cancel":
        assert await tap(app, buttons["Cancel"], message_id=message_id) == "Cancelled"
        await tap(app, yes, message_id=message_id)  # gone with the cancel
    else:
        app.dispatch.now.advance(minutes=app.config.menu_card_minutes + 1)
        assert "expired" in await tap(app, yes, message_id=message_id)
    assert (app.home.root / "memory/places/the-gym.md").read_text() == TAGGED
    assert not (app.home.root / "memory/places/climbing-wall.md").exists() and not (app.home.root / "memory/places/boulder-room.md").exists()


@pytest.mark.parametrize("make", [
    lambda app: ctx(app, scope="friend_dm", chat_id=FRIEND, sender_id=FRIEND),
    lambda app: ctx(app, scope="group", chat_id=GROUP, sender_id=OWNER),
    lambda app: ctx(app, sender_id=FRIEND),  # someone else in the owner's DM
])
async def test_outside_the_owners_dm_a_call_files_no_card(make_app, make):
    app = make_app()
    seed(app)
    assert (await RENAME_NOTE_TOOL.handler({"kind": "place", "note": "the gym", "new_name": "Wall"}, make(app))).startswith("error")
    assert (await SET_PREFERRED_NAME_TOOL.handler({"name": "Rob"}, make(app))).startswith("error")
    assert cards_sent(app) == []


async def test_the_same_request_twice_files_one_card(make_app):
    app = make_app()
    seed(app)
    await rename_card(app)
    again = json.loads(await RENAME_NOTE_TOOL.handler({"kind": "place", "note": "the-gym", "new_name": "climbing wall"}, ctx(app)))
    assert "already waiting" in again["card"] and len(cards_sent(app)) == 1


async def test_a_card_whose_name_was_taken_since_does_nothing_on_the_tap(make_app):
    app = make_app()
    seed(app)
    _, _, message_id, buttons = await rename_card(app)
    put(app.home, "memory/places/climbing-wall.md", "- Someone else's wall {any}\n")
    assert "already a place called climbing wall" in await tap(app, buttons["Rename"], message_id=message_id)
    assert app.bot.of("markup")[-1][3].inline_keyboard[0][0].text == "Not done"
    assert (app.home.root / "memory/places/the-gym.md").read_text() == TAGGED


async def test_a_refused_request_files_no_card(make_app):
    app = make_app()
    seed(app)
    put(app.home, "memory/places/wall.md", "- Taken {any}\n")
    assert "already a place called wall" in await RENAME_NOTE_TOOL.handler({"kind": "place", "note": "the gym", "new_name": "Wall"}, ctx(app))
    assert "no place called" in await RENAME_NOTE_TOOL.handler({"kind": "place", "note": "nowhere", "new_name": "X"}, ctx(app))
    assert "doesn't know" in await SET_PREFERRED_NAME_TOOL.handler({"name": "Rob", "user_id": 99}, ctx(app))
    assert cards_sent(app) == []


# ---- through the live reply turn ------------------------------------------------------------


def rename_call(note="the gym", new="Climbing Wall"):
    return {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
        "name": "rename_note", "arguments": json.dumps({"kind": "place", "note": note, "new_name": new}),
    }}]}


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
    {"text": "rename the gym to Climbing Wall please"},  # the owner's own words
    {"text": "rename the gym to Climbing Wall", "forward_origin": MessageOriginHiddenUser(type="hidden_user", date=0, sender_user_name="x")},
])
async def test_in_a_live_reply_turn_any_request_at_most_files_a_card(make_app, asked):
    app = make_app()
    seed(app)
    results = await reply_turn(app, asked, call=rename_call())
    assert (app.home.root / "memory/places/the-gym.md").read_text() == TAGGED
    assert not (app.home.root / "memory/places/climbing-wall.md").exists()
    assert any("Sent the owner a card" in result for result in results)
    _, message_id, buttons = cards_sent(app)[-1]
    await tap(app, buttons["Rename"], message_id=message_id)
    assert (app.home.root / "memory/places/climbing-wall.md").exists()


# ---- preferred name -------------------------------------------------------------------------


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
    assert (await app.store.people_names())["7"] == "Rob"


async def test_a_preferred_name_is_kept_in_one_spelling(make_app, browser):
    app = make_app()
    await person(app)
    async with browser(app) as client:
        reply = await client.post("/api/memory/preferred-name", json={"person": 7, "name": "Zoë"}, headers=JSON)
    assert reply.json()["name"] == "Zoë" and (await app.store.people_names())["7"] == "Zoë"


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
    assert (await app.store.people_names())["7"] == "Robin Example"


async def test_an_unknown_person_has_no_preferred_name_to_set(make_app, browser):
    async with browser(make_app()) as client:
        assert (await client.post("/api/memory/preferred-name", json={"person": 99, "name": "Rob"}, headers=JSON)).status_code == 404


# ---- rename ---------------------------------------------------------------------------------


async def test_a_rename_moves_the_note_with_its_lines_tags_references_and_photo(make_app, browser):
    app = make_app()
    seed(app)
    await app.place_photos.save("the-gym", photo())
    async with browser(app) as client:
        reply = await rename(client)
    body = reply.json()
    assert reply.status_code == 200 and body["file"] == "memory/places/climbing-wall.md"
    home = app.home.root
    assert not (home / "memory/places/the-gym.md").exists() and not (home / "memory/places/the-gym.former.md").exists()
    # The lines, their tags (a chat, any, and an untagged owner-only line) and the folder are as they were.
    assert (home / "memory/places/climbing-wall.md").read_text() == TAGGED.replace("place:the-gym", "place:climbing-wall")
    assert (home / "memory/places/climbing-wall.former.md").read_text().startswith("- Old line")
    # Every live note now names it by the new key; an archived note is a record and is left alone.
    assert "place:climbing-wall|person:7" in (home / "memory/people/7.md").read_text()
    assert "place:climbing-wall|project:the-gym" in (home / "memory/chats/-1001.md").read_text()  # the project of that name is another entity
    assert "{entities place:climbing-wall}" in (home / "memory/WORLD.md").read_text()
    assert "place:the-gym" in (home / "memory/people/7.former.md").read_text()
    assert (home / "memory/projects/the-gym.md").read_text() == "- A project that shares the name {any}\n"
    assert app.place_photos.has("climbing-wall") and not app.place_photos.has("the-gym")
    assert app.home.entity_aliases() == {"place:the-gym": "place:climbing-wall"}
    assert json.loads((home / "memory/renames.json").read_text())["pending"] is None


async def test_the_old_name_keeps_resolving_even_from_an_archived_note(make_app, browser):
    app = make_app()
    seed(app)
    await app.place_photos.save("the-gym", photo())
    async with browser(app) as client:
        await rename(client)
        archived = (await client.get("/api/memory/file", params={"file": "memory/people/7.former.md"})).json()
        assert archived["entities"]["place:the-gym"] == "climbing wall"  # the chip reads as the note it became
        opened = (await client.get("/api/memory/file", params={"file": "memory/places/the-gym.md"})).json()  # a prior link
        assert opened["file"] == "memory/places/climbing-wall.md" and "Open late" in opened["content"]
        # A bookmark to its former file opens the former file it has now, not the note (finding 6).
        former = await client.get("/api/memory/file", params={"file": "memory/places/the-gym.former.md"})
        assert former.status_code == 200 and former.json()["file"] == "memory/places/climbing-wall.former.md"
        assert "Old line" in former.json()["content"]
        assert (await client.get("/api/world/places/the-gym/photo")).status_code == 200
        assert (await client.get("/api/memory/file", params={"file": "memory/places/never-was.md"})).status_code == 404
        listed = {f["path"]: f["label"] for s in (await client.get("/api/memory")).json()["sections"] for f in s["files"]}
    assert "memory/places/the-gym.md" not in listed and listed["memory/places/climbing-wall.md"] == "Place · climbing wall"


async def test_a_search_by_the_old_name_finds_the_renamed_note(make_app, browser):
    app = make_app()
    seed(app)
    await app.knowledge.refresh()
    async with browser(app) as client:
        await rename(client)
    await app.knowledge.refresh()
    hits = await app.knowledge.search("the-gym", requester_chat_id=OWNER, owner=True, mode="entity")
    assert {hit.file for hit in hits} >= {"memory/places/climbing-wall.md"}
    assert "person:7" in await app.knowledge.related("place:the-gym", requester_chat_id=OWNER, owner=True)
    assert not [hit for hit in hits if hit.file == "memory/places/the-gym.md"]


async def test_the_dashboards_default_search_finds_a_note_by_its_earlier_name(make_app, browser):
    app = make_app()
    put(app.home, "memory/places/the-bakery.md", "- Sourdough on Fridays {any}\n")
    async with browser(app) as client:
        await rename(client, key="the-bakery", name="Corner Shop")
    for query in ("the bakery", "the-bakery", "bakery"):
        found = await global_search.search_all(app.store, app.home, query)
        assert [hit.ref for hit in found["memory"]] == ["memory/places/corner-shop.md"], query


async def test_a_taken_name_changes_nothing(make_app, browser):
    app = make_app()
    seed(app)
    put(app.home, "memory/places/gym-two.md", "- Another {any}\n")
    before = files(app)
    async with browser(app) as client:
        assert (await rename(client, name="Gym Two")).status_code == 409
        assert (await rename(client, name="the gym")).status_code == 409  # its own name
    assert files(app) == before
    assert app.home.entity_aliases() == {}


@pytest.mark.parametrize("history", [True, False])
async def test_a_former_file_in_the_way_is_a_collision_whether_or_not_the_note_has_history(make_app, browser, history):
    app = make_app()
    put(app.home, "memory/places/the-gym.md", TAGGED)
    if history:
        put(app.home, "memory/places/the-gym.former.md", "- Old line [former 2026-01-01: replaced]\n")
    put(app.home, "memory/places/wall.former.md", "- A note that was removed [former 2026-01-01: removed]\n")
    async with browser(app) as client:
        reply = await rename(client, name="Wall")
    assert reply.status_code == 409 and "already a place called wall" in reply.json()["detail"]
    assert (app.home.root / "memory/places/the-gym.md").exists() and not (app.home.root / "memory/places/wall.md").exists()
    assert (app.home.root / "memory/places/wall.former.md").read_text().startswith("- A note that was removed")


async def test_an_earlier_name_of_another_note_is_taken_but_the_note_can_go_back(make_app, browser):
    app = make_app()
    seed(app)
    put(app.home, "memory/places/cafe.md", "- Coffee {any}\n")
    async with browser(app) as client:
        assert (await rename(client)).status_code == 200  # the-gym -> climbing-wall
        assert (await rename(client, key="cafe", name="The Gym")).status_code == 409  # the-gym now belongs to the wall
        again = await rename(client, key="the-gym", name="Bouldering")  # its earlier name still finds it: climbing-wall -> bouldering
        assert again.status_code == 200 and again.json()["file"] == "memory/places/bouldering.md"
        assert app.home.entity_aliases() == {"place:the-gym": "place:bouldering", "place:climbing-wall": "place:bouldering"}
        back = await rename(client, key="bouldering", name="The Gym")
        assert back.status_code == 200
        assert app.home.entity_aliases() == {"place:climbing-wall": "place:the-gym", "place:bouldering": "place:the-gym"}
        # A place can't be added under an earlier name of another one.
        assert (await client.post("/api/world/place", json={"name": "Bouldering", "note": "x"}, headers=JSON)).status_code == 409


async def test_a_project_and_a_goal_rename_inside_their_own_folders(make_app, browser):
    app = make_app()
    put(app.home, "memory/projects/book.md", "- A book {any} {entities project:book}\n- Draft two\n")
    put(app.home, "memory/goals/run.md", "- Run a 10k {chat 55}\n")
    put(app.home, "memory/places/book.md", "- A shop {any}\n")
    async with browser(app) as client:
        assert (await rename(client, kind="project", key="book", name="Picture Book")).json()["file"] == "memory/projects/picture-book.md"
        assert (await rename(client, kind="goal", key="run", name="Race Day")).json()["file"] == "memory/goals/race-day.md"
    assert (app.home.root / "memory/projects/picture-book.md").read_text() == "- A book {any} {entities project:picture-book}\n- Draft two\n"
    assert (app.home.root / "memory/goals/race-day.md").read_text() == "- Run a 10k {chat 55}\n"  # still the chat's own line
    assert (app.home.root / "memory/places/book.md").exists()  # the place of the same name is another entity


@pytest.mark.parametrize("key", ["nope", "../people/7", "x" * 70])
async def test_an_unknown_or_bad_key_is_refused(make_app, browser, key):
    app = make_app()
    seed(app)
    async with browser(app) as client:
        assert (await rename(client, key=key)).status_code in (404, 422)
    assert (app.home.root / "memory/places/the-gym.md").exists()


async def test_a_name_with_nothing_usable_is_refused(make_app, browser):
    app = make_app()
    seed(app)
    async with browser(app) as client:
        assert (await rename(client, name="!!!")).status_code == 422
    assert (app.home.root / "memory/places/the-gym.md").exists()


# ---- exact source keys, one destination key per spelling (finding 9) ----------------------


async def test_a_source_key_is_used_exactly_as_its_file_is_called(make_app, browser):
    app = make_app()
    put(app.home, "memory/places/a--b.md", "- Two dashes {any} {entities place:a--b}\n")
    put(app.home, "memory/places/a-b.md", "- One dash {any}\n")
    async with browser(app) as client:
        reply = await rename(client, key="a--b", name="Twin Dash")
    assert reply.status_code == 200
    assert (app.home.root / "memory/places/twin-dash.md").read_text() == "- Two dashes {any} {entities place:twin-dash}\n"
    assert (app.home.root / "memory/places/a-b.md").read_text() == "- One dash {any}\n"  # the other note is untouched


@pytest.mark.parametrize("spelling", ["Café", "Café", "CAFÉ"])
async def test_every_spelling_of_a_name_gives_one_key(make_app, browser, spelling):
    app = make_app()
    put(app.home, "memory/places/the-gym.md", TAGGED)
    put(app.home, "memory/places/corner.md", "- Corner {any}\n")
    async with browser(app) as client:
        assert (await rename(client, name="Café")).json()["file"] == "memory/places/cafe.md"
        assert (await rename(client, key="corner", name=spelling)).status_code == 409  # the same name, typed another way
    assert slugify(spelling) == "cafe"


# ---- preserved bytes (finding 8) ------------------------------------------------------------


def test_a_reference_rewrite_changes_only_the_moved_references():
    moved = {"place:old": "place:new"}
    assert notes.retarget_entities("- a {entities place:x|place:x}\r\n", moved) == "- a {entities place:x|place:x}\r\n"
    assert notes.retarget_entities("- a {entities place:old|person:7}\r\n- b\r\n", moved) == "- a {entities place:new|person:7}\r\n- b\r\n"
    assert notes.retarget_entities("- a {entities place:new|place:old}", moved) == "- a {entities place:new}"
    assert notes.retarget_entities("- a {entities project:old}", moved) == "- a {entities project:old}"


async def test_a_rename_keeps_every_unrelated_byte_line_endings_and_duplicate_tags(make_app, browser):
    app = make_app()
    put(app.home, "memory/places/the-gym.md", "- Gym {any}\n")
    crlf = b"- Went to the gym {chat -1001} {entities place:the-gym|person:7}\r\n- Other {entities person:7|person:7}\r\n"
    unrelated = b"- Twice {entities place:x|place:x}\r\n- Plain line\r\n"
    (app.home.root / "memory/people").mkdir(parents=True)
    (app.home.root / "memory/people/7.md").write_bytes(crlf)
    (app.home.root / "memory/people/8.md").write_bytes(unrelated)
    async with browser(app) as client:
        assert (await rename(client, name="Wall")).status_code == 200
    assert (app.home.root / "memory/people/7.md").read_bytes() == crlf.replace(b"place:the-gym", b"place:wall")
    assert (app.home.root / "memory/people/8.md").read_bytes() == unrelated


# ---- old-path writes land in the renamed note (finding 4) ------------------------------------


async def test_a_write_to_an_earlier_name_lands_in_the_renamed_note(make_app, browser):
    app = make_app()
    seed(app)
    async with browser(app) as client:
        await rename(client)
    root = app.home.root
    # The memory pass or the import organizer with a plan made before the rename.
    result = app.home.memory_write("memory/places/the-gym.md", "add", "Has a cafe", source="-1001", entities=("place:the-gym",))
    assert result.ok and not (root / "memory/places/the-gym.md").exists()
    assert "- Has a cafe {chat -1001} {entities place:climbing-wall}" in (root / "memory/places/climbing-wall.md").read_text()
    # A line written elsewhere that names the old key names the new one.
    assert app.home.memory_write("memory/people/7.md", "add", "Likes it {entities place:the-gym}").ok
    assert "Likes it {entities place:climbing-wall}" in (root / "memory/people/7.md").read_text()
    assert not (root / "memory/places/the-gym.md").exists()


async def test_an_approved_edit_proposed_before_or_after_a_rename_lands_in_the_renamed_note(make_app, browser):
    app = make_app()
    app.config = app.config.model_copy(update={"memory_self_edit": True})
    seed(app)
    edit = {"file": "memory/places/the-gym.md", "op": "add", "text": "- Shoes for hire", "reason": "the owner said so"}
    _, before = memory_edit.prepare_proposal(app.config, app.home, edit)
    async with browser(app) as client:
        await rename(client)
    _, after = memory_edit.prepare_proposal(app.config, app.home, {**edit, "text": "- Chalk allowed"})
    assert after["file"] == "memory/places/climbing-wall.md" and after["existed"] is True
    memory_edit.apply_proposal(app.config, app.home, before)
    memory_edit.apply_proposal(app.config, app.home, after)
    root = app.home.root
    assert not (root / "memory/places/the-gym.md").exists()
    text = (root / "memory/places/climbing-wall.md").read_text()
    assert "Shoes for hire" in text and "Chalk allowed" in text and "place:the-gym" not in text


async def test_a_dashboard_save_to_an_earlier_name_saves_the_renamed_note(make_app, browser):
    app = make_app()
    seed(app)
    async with browser(app) as client:
        await rename(client)
        opened = (await client.get("/api/memory/file", params={"file": "memory/places/the-gym.md"})).json()
        saved = await client.post("/api/memory/save", headers=JSON, json={
            "file": "memory/places/the-gym.md", "content": opened["content"] + "- New line {any}\n", "version": opened["version"],
        })
    assert saved.status_code == 200 and not (app.home.root / "memory/places/the-gym.md").exists()
    assert "New line" in (app.home.root / "memory/places/climbing-wall.md").read_text()


# ---- interrupted renames finish or roll back (finding 2) -------------------------------------


EXPECTED = {
    "memory/places/climbing-wall.md": TAGGED.replace("place:the-gym", "place:climbing-wall"),
    "memory/people/7.md": "- Climbs on Thursdays {chat -1001} {entities place:climbing-wall|person:7}\n",
    "memory/chats/-1001.md": "- Group went climbing {entities place:climbing-wall|project:the-gym}\n",
    "memory/WORLD.md": "## Routine\n- Thursday evening: usually gym {entities place:climbing-wall}\n",
}


def fail_at(monkeypatch, step):
    """Make one step of a rename raise, the way a crash or a full disk stops it there."""
    calls = {"save": 0, "move": 0}
    save, move, write, replace = Home._save_renames, Home._move_note, Home._write_regular, os.replace

    def failing_save(self, *args):
        calls["save"] += 1
        if (step, calls["save"]) in (("record", 1), ("finish", 2)):
            raise OSError("stopped")
        return save(self, *args)

    def failing_move(self, *args):
        calls["move"] += 1
        if (step, calls["move"]) in (("note", 1), ("former", 2)):
            raise OSError("stopped")
        return move(self, *args)

    def failing_write(self, rel, content):
        if step == "references" and rel == "memory/people/7.md":
            raise OSError("stopped")
        return write(self, rel, content)

    def failing_replace(src, dest):
        if step == "photo" and str(src).endswith(".jpg"):
            raise OSError("stopped")
        return replace(src, dest)

    monkeypatch.setattr(Home, "_save_renames", failing_save)
    monkeypatch.setattr(Home, "_move_note", failing_move)
    monkeypatch.setattr(Home, "_write_regular", failing_write)
    monkeypatch.setattr(home_module.os, "replace", failing_replace)


@pytest.mark.parametrize("step", ["record", "note", "former", "references", "photo", "finish"])
async def test_a_rename_stopped_at_any_step_finishes_or_rolls_back_at_the_next_start(make_app, monkeypatch, step):
    app = make_app()
    seed(app)
    await app.place_photos.save("the-gym", photo())
    before = files(app)
    with monkeypatch.context() as patch:
        fail_at(patch, step)
        with pytest.raises(entity_ops.OpError):
            await entity_ops.rename_entity(app, "place", "the-gym", "climbing-wall")
    root = app.home.root
    if step not in ("record", "note"):  # once the note has moved, its earlier name resolves, before any recovery
        assert app.home.current_rel("memory/places/the-gym.md") == "memory/places/climbing-wall.md"
    await entity_ops.recover(app)  # the next start
    assert app.home._renames()[1] is None
    if step in ("record", "note"):  # nothing had moved: the rename is undone and every file is as it was
        assert {k: v for k, v in files(app).items() if k != "memory/renames.json"} == before
        assert app.home.entity_aliases() == {}
        return
    for rel, text in EXPECTED.items():
        assert (root / rel).read_text() == text, rel
    assert not (root / "memory/places/the-gym.md").exists() and not (root / "memory/places/the-gym.former.md").exists()
    assert (root / "memory/places/climbing-wall.former.md").read_text().startswith("- Old line")
    assert app.place_photos.has("climbing-wall") and not app.place_photos.has("the-gym")
    assert app.home.entity_aliases() == {"place:the-gym": "place:climbing-wall"}
    events = [row[0] for row in app.store._conn.execute("SELECT text FROM messages WHERE role = 'event'")]
    assert any("Finished renaming the place the-gym to climbing-wall after a restart" in text for text in events)


async def test_a_write_while_a_rename_is_cut_short_lands_in_the_renamed_note(make_app, monkeypatch):
    app = make_app()
    seed(app)
    with monkeypatch.context() as patch:
        fail_at(patch, "references")
        with pytest.raises(entity_ops.OpError):
            await entity_ops.rename_entity(app, "place", "the-gym", "climbing-wall")
    assert app.home.memory_write("memory/places/the-gym.md", "add", "Written meanwhile {any}").ok
    assert not (app.home.root / "memory/places/the-gym.md").exists()
    # The next rename finishes the one cut short first.
    put(app.home, "memory/places/cafe.md", "- Coffee {any}\n")
    await entity_ops.rename_entity(app, "place", "cafe", "coffee-bar")
    assert "Written meanwhile" in (app.home.root / "memory/places/climbing-wall.md").read_text()
    assert app.home.entity_aliases() == {"place:the-gym": "place:climbing-wall", "place:cafe": "place:coffee-bar"}


async def test_a_rename_the_files_disagree_with_blocks_until_the_owner_sorts_it(make_app, monkeypatch):
    app = make_app()
    seed(app)
    with monkeypatch.context() as patch:
        fail_at(patch, "former")
        with pytest.raises(entity_ops.OpError):
            await entity_ops.rename_entity(app, "place", "the-gym", "climbing-wall")
    put(app.home, "memory/places/climbing-wall.former.md", "- Someone else's history\n")  # put there by hand meanwhile
    await entity_ops.recover(app)
    with pytest.raises(RenameRefused, match="another file"):
        app.home.finish_rename()
    put(app.home, "memory/places/cafe.md", "- Coffee {any}\n")
    with pytest.raises(entity_ops.OpError, match="another file"):
        await entity_ops.rename_entity(app, "place", "cafe", "coffee-bar")
    assert (app.home.root / "memory/places/cafe.md").exists()


# ---- overlapping renames (finding 3) ---------------------------------------------------------


def test_overlapping_renames_run_one_after_the_other(tmp_path, monkeypatch):
    home = Home(tmp_path)
    put(home, "memory/places/old.md", "- First {any} {entities place:old}\n")
    paused, release = threading.Event(), threading.Event()
    save = Home._save_renames

    def slow_save(self, aliases, pending):
        if pending is None and threading.current_thread().name == "first":
            paused.set()  # old -> middle has moved its files and is about to write its earlier name
            assert release.wait(5)
        return save(self, aliases, pending)

    monkeypatch.setattr(Home, "_save_renames", slow_save)
    errors: list[BaseException] = []

    def run(old, new):
        try:
            home.rename_entity_note("place", old, new)
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    first = threading.Thread(target=run, args=("old", "middle"), name="first")
    first.start()
    assert paused.wait(5)
    second = threading.Thread(target=run, args=("middle", "final"), name="second")
    second.start()
    second.join(0.3)
    assert second.is_alive()  # it waits for the first rename to finish, alias and all
    release.set()
    first.join(5)
    second.join(5)
    assert errors == []
    assert home.entity_aliases() == {"place:old": "place:final", "place:middle": "place:final"}
    assert home.current_rel("memory/places/old.md") == "memory/places/final.md"
    assert (tmp_path / "memory/places/final.md").read_text() == "- First {any} {entities place:final}\n"


# ---- the startup hook ------------------------------------------------------------------------


def test_startup_finishes_a_rename_before_anything_else_writes():
    source = (home_module.__file__.rsplit("/", 1)[0]) + "/cli.py"
    text = open(source, encoding="utf-8").read()
    assert text.index("await entity_ops.recover(app)") < text.index("app.dispatch.start()")
    assert text.index("await entity_ops.recover(app)") < text.index("async with serving(app, auth)")


def test_the_rename_record_holds_the_earlier_names(tmp_path):
    home = Home(tmp_path)
    put(home, "memory/goals/run.md", "- Run {any}\n")
    done = home.rename_entity_note("goal", "run", "race")
    assert (done.kind, done.old, done.new, done.updated_notes, done.photo) == ("goal", "run", "race", 0, False)
    assert json.loads((tmp_path / "memory/renames.json").read_text()) == {"aliases": {"goal:run": "goal:race"}, "pending": None}
