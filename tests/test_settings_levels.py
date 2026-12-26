"""The Settings API for Off, Ask first and Allow (K2 design §7.2, §7.3, §9.1)."""

from __future__ import annotations

import asyncio
import json
import tomllib

import pytest

from dom import access
from dom.config import load_config
from dom.desktop.permissions import ACTIONS, NO_ALLOW_POLICY
from test_opener_asks import TITLE, the_card, tick
from test_openers import Draw, group_permissions, ready_chat
from test_web_model_settings import ORIGIN_HEADER, PERMISSIONS, START, dashboard  # noqa: F401  (dashboard: the fixture)
from tghelpers import GROUP

LEVEL = PERMISSIONS + "/level"
FLAG_ON = "[ask_first]\nenabled = true\n\n"


def write(path, text: str = "") -> None:
    path.write_text(START.replace("[custom]", text + "[custom]"))


async def read(client) -> dict:
    view = (await client.get(PERMISSIONS)).json()
    view["by_id"] = {item["id"]: item for item in view["items"]}
    view["by_action"] = {item["id"]: item for item in view["actions"]}
    return view


async def set_level(client, view, kind, id_, level, revision=None):
    if revision is None:
        revision = (view["by_id"] if kind == "setting" else view["by_action"])[id_]["level_revision"]
    return await client.post(LEVEL, headers=ORIGIN_HEADER, json={"kind": kind, "id": id_, "level": level, "revision": revision})


def saved(path) -> dict:
    return tomllib.loads(path.read_text())


# ---- reading ---------------------------------------------------------------------------------------------------


async def test_each_control_offers_only_its_levels(dashboard):
    app, path, browser = dashboard
    async with browser() as client:
        view = await read(client)
    items = view["by_id"]
    assert items["openers_groups"]["levels"] == items["openers_friends"]["levels"] == ["off", "allow"]  # flag off
    assert items["memory_self_edit"]["levels"] == ["off", "ask"]
    assert (items["cross_chat_auto_send"]["levels"], items["cross_chat_auto_send"]["level"]) == (["ask", "allow"], "allow")
    assert items["openers"]["levels"] == ["off", "allow"]  # no Ask first in the owner's own DM
    assert all(item["level_revision"] == view["revision"] for item in view["items"])
    assert list(view["by_action"]) == list(ACTIONS)
    for action, row in view["by_action"].items():
        assert row["levels"] == (["off", "ask"] if action in NO_ALLOW_POLICY else ["off", "ask", "allow"])


async def test_with_the_flag_on_openers_offer_ask_first(dashboard):
    app, path, browser = dashboard
    write(path, FLAG_ON + "[openers]\ngroups = false\n\n")
    app.config = load_config(path.parent)
    async with browser() as client:
        view = await read(client)
    assert view["by_id"]["openers_groups"]["levels"] == ["off", "ask", "allow"]


# ---- setting levels --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("level", "groups", "key"), [("off", False, None), ("ask", False, True), ("allow", True, None)])
async def test_each_opener_level_is_one_write_of_the_documented_values(dashboard, level, groups, key):
    app, path, browser = dashboard
    start = "false" if level == "allow" else "true"  # a change, so the file is replaced
    write(path, FLAG_ON + f"[openers]\ngroups = {start}\n\n")
    app.config = load_config(path.parent)
    async with browser() as client:
        view = await read(client)
        before = path.read_text()
        response = await set_level(client, view, "setting", "openers_groups", level)
        assert response.status_code == 200, response.text
        after = response.json()
    stored = saved(path)
    assert stored["openers"]["groups"] is groups
    assert stored["ask_first"].get("openers_groups") is key
    assert path.with_name("config.toml.bak").read_text() == before  # one file replace
    assert access.level(app.config, "openers_groups") == level == access.level(load_config(path.parent), "openers_groups")
    assert next(item for item in after["items"] if item["id"] == "openers_groups")["level"] == level
    events = [row[0] for row in app.store._conn.execute("SELECT text FROM messages WHERE role = 'event'")]
    word = {"off": "Off", "ask": "Ask first", "allow": "Allow"}[level]
    assert f"Set 'Start conversations in groups' to {word}" in events


async def test_ask_first_is_refused_while_the_flag_is_off(dashboard):
    app, path, browser = dashboard
    async with browser() as client:
        view = await read(client)
        response = await set_level(client, view, "setting", "openers_groups", "ask")
    assert response.status_code == 409 and "can't be set to Ask first" in response.text
    assert path.read_text() == START


async def test_a_level_a_control_does_not_offer_is_refused(dashboard):
    app, path, browser = dashboard
    async with browser() as client:
        view = await read(client)
        for id_, level in (("memory_self_edit", "allow"), ("cross_chat_auto_send", "off"), ("leak_check", "ask")):
            response = await set_level(client, view, "setting", id_, level)
            assert response.status_code == 409, (id_, level)
        unknown = await set_level(client, view, "setting", "web", "off", revision=view["revision"])
        assert unknown.status_code == 422
    assert path.read_text() == START


async def test_the_mapped_switches_save_their_meaning(dashboard):
    app, path, browser = dashboard
    async with browser() as client:
        view = await read(client)
        response = await set_level(client, view, "setting", "memory_self_edit", "ask")
        assert response.status_code == 200
        view = await read(client)
        response = await set_level(client, view, "setting", "cross_chat_auto_send", "ask")
        assert response.status_code == 200
    assert app.config.memory_self_edit is True and app.config.cross_chat_auto_send is False
    events = [row[0] for row in app.store._conn.execute("SELECT text FROM messages WHERE role = 'event'")]
    assert "Set 'Let Dom edit his own memory' to Ask first" in events


async def test_a_stale_revision_is_refused_and_the_file_is_untouched(dashboard):
    app, path, browser = dashboard
    write(path, FLAG_ON)
    app.config = load_config(path.parent)
    async with browser() as client:
        view = await read(client)
        assert (await set_level(client, view, "setting", "leak_check", "off")).status_code == 200
        before = path.read_bytes()
        response = await set_level(client, view, "setting", "openers_groups", "ask")  # the first tab's revision
    assert response.status_code == 409 and "Configuration changed" in response.text
    assert path.read_bytes() == before


async def test_the_old_switch_write_clears_a_hidden_ask_first(dashboard):
    app, path, browser = dashboard
    write(path, FLAG_ON.replace("\n\n", "\nopeners_groups = true\n\n") + "[openers]\ngroups = false\n\n")
    app.config = load_config(path.parent)
    assert access.level(app.config, "openers_groups") == "ask"
    async with browser() as client:
        revision = (await client.get(PERMISSIONS)).json()["revision"]
        response = await client.post(PERMISSIONS, headers=ORIGIN_HEADER, json={
            "revision": revision, "id": "openers_groups", "enabled": False,
        })
        assert response.status_code == 200, response.text
    assert "openers_groups" not in saved(path)["ask_first"]
    assert access.level(app.config, "openers_groups") == "off"


# ---- desktop and Google actions --------------------------------------------------------------------------------


async def test_an_action_level_is_saved_against_its_own_revision(dashboard):
    app, path, browser = dashboard
    async with browser() as client:
        view = await read(client)
        assert (await set_level(client, view, "action", "calendar_add", "allow")).status_code == 200
        # a second save on another action with the same page's revisions still goes through
        response = await set_level(client, view, "action", "gmail_draft", "off")
        assert response.status_code == 200
        assert {row["id"]: row["level"] for row in response.json()["actions"]}["gmail_draft"] == "off"
        stale = await set_level(client, view, "action", "calendar_add", "off")
        assert stale.status_code == 409 and "changed since you looked" in stale.text
        refused = await set_level(client, view, "action", "type_secret", "allow")
        assert refused.status_code == 409
    policies = await app.desktop_permissions.get_policies()
    assert (policies["calendar_add"], policies["gmail_draft"], policies["type_secret"]) == ("allow", "never", "ask")
    assert path.read_text() == START  # actions live in the store, not config.toml


# ---- Off while an opener card waits ----------------------------------------------------------------------------


async def opener_card(app, path, monkeypatch):
    write(path, FLAG_ON.replace("\n\n", "\nopeners_groups = true\n\n") + "[openers]\ngroups = false\n\n")
    app.config = load_config(path.parent).model_copy(update={"leak_check": False})
    app.dispatch.openers.rng = Draw(0)
    group_permissions(app, monkeypatch)
    await ready_chat(app, GROUP)
    await app.store.set_chat_auth_status(GROUP, "approved", title=TITLE)
    await tick(app)
    return await the_card(app)


@pytest.mark.parametrize("write_with", ["level", "switch"])
async def test_off_drops_a_waiting_opener_card(dashboard, monkeypatch, write_with):
    app, path, browser = dashboard
    card = await opener_card(app, path, monkeypatch)
    async with browser() as client:
        view = await read(client)
        if write_with == "level":
            response = await set_level(client, view, "setting", "openers_groups", "off")
        else:
            response = await client.post(PERMISSIONS, headers=ORIGIN_HEADER, json={
                "revision": view["revision"], "id": "openers_groups", "enabled": False,
            })
        assert response.status_code == 200, response.text
    [item] = await app.store.cross_chat_items()
    assert (item["status"], item["drop_reason"]) == ("dropped", "switched off")
    assert await app.proposals.decide(card["id"], True, revision=card["revision"]) == "already handled"


async def test_ask_first_to_allow_leaves_a_waiting_card_waiting(dashboard, monkeypatch):
    app, path, browser = dashboard
    card = await opener_card(app, path, monkeypatch)
    async with browser() as client:
        view = await read(client)
        assert (await set_level(client, view, "setting", "openers_groups", "allow")).status_code == 200
    [item] = await app.store.cross_chat_items()
    assert item["status"] == "awaiting_approval"
    assert json.loads((await app.store.get_proposal(card["id"]))["body_json"])["opener"]["scope"] == "group"
    await asyncio.sleep(0)
    assert app.bot.of("send", GROUP) == []


async def test_group_mail_level_takes_effect_at_once_and_never_uses_a_binary_permission(dashboard):
    app, path, browser = dashboard
    async with browser() as client:
        original = await read(client)
        item = original["by_id"]["owner_group_mail"]
        assert item["level"] == "allow" and item["levels"] == ["off", "ask", "allow"]
        denied = await client.post(PERMISSIONS, headers=ORIGIN_HEADER, json={
            "revision": original["revision"], "id": item["id"], "enabled": True
        })
        assert denied.status_code == 422
        for level, expected in (("ask", "preview"), ("off", "off"), ("allow", "requested")):
            view = await read(client)
            saved = await set_level(client, view, "setting", item["id"], level)
            assert saved.status_code == 200
            assert load_config(path.parent).owner_group_mail == app.config.owner_group_mail == expected
            assert (await read(client))["by_id"]["owner_group_mail"]["enabled"] == (level != "off")
        stale = await set_level(client, original, "setting", item["id"], "off")
        assert stale.status_code == 409
        assert app.config.owner_group_mail == "requested"
