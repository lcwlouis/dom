"""Plugin pages, stage C PR 11: an offline storage plugin keeps 64 KB per chat (spec §7, decision 6)."""

import sqlite3

import pytest

from dom.plugins.manifest import Manifest
from dom.store.store import Store
from test_plugin_pages_serve import approved, call, client
from test_plugin_pages_share import FRIEND, GROUP, init_data, opened_share, shared, sharing, state_for

HEAD = 'name = "tally"\ndescription = "Keep a tally"\nversion = "1"\nstorage = true\n'
TOOL = '[[tools]]\nname = "count"\ndescription = "Count"\nparameters = {type = "object"}\n'
MANIFEST = (HEAD + TOOL + 'scopes = ["owner_dm", "group"]\n'
            + '[page]\nentry = "page/index.html"\ntitle = "Tally"\nscopes = ["owner_dm", "group"]\n')


def test_an_offline_storage_plugin_may_offer_its_tools_and_page_in_chats():
    manifest = Manifest.parse(MANIFEST)
    assert manifest.tools[0].scopes == ("owner_dm", "group") and manifest.page.scopes == ("owner_dm", "group")
    assert Manifest.parse(HEAD + TOOL + 'scopes = ["friend_dm"]\n').tools[0].scopes == ("friend_dm",)
    with pytest.raises(ValueError, match="commands"):  # a command still runs only in the owner's DM
        Manifest.parse(HEAD + TOOL + '[[commands]]\nname = "echo"\ndescription = "Echo"\nscopes = ["group"]\n')
    network = HEAD.replace("storage = true", "network = true")
    with pytest.raises(ValueError, match="owner_dm"):
        Manifest.parse(network + TOOL + 'scopes = ["group"]\n')


async def test_each_chat_has_a_partition_of_its_own(tmp_path):
    store = Store(tmp_path, owner_id=1)
    try:
        await store.stage_plugins([("tally", "h1", '{"storage": true}'), ("other", "h2", '{"storage": true}')])
        with pytest.raises(ValueError, match="approved"):
            store.write_plugin_storage("tally", "h1", '{"n": 1}', chat=-100)
        for name, digest in (("tally", "h1"), ("other", "h2")):
            await store.set_plugin_status(name, digest, "approved")
        store.write_plugin_storage("tally", "h1", '{"where": "dm"}')
        store.write_plugin_storage("tally", "h1", '{"where": "a"}', chat=-100)
        store.write_plugin_storage("tally", "h1", '{"where": "b"}', chat=-200)
        store.write_plugin_storage("other", "h2", '{"where": "other a"}', chat=-100)
        assert store.read_plugin_storage("tally", "h1") == '{"where": "dm"}'
        assert store.read_plugin_storage("tally", "h1", chat=-100) == '{"where": "a"}'
        assert store.read_plugin_storage("tally", "h1", chat=-200) == '{"where": "b"}'
        assert store.read_plugin_storage("tally", "h1", chat=-300) is None  # a new chat starts empty
        assert store.read_plugin_storage("other", "h2", chat=-100) == '{"where": "other a"}'
        with pytest.raises(sqlite3.IntegrityError):  # the 64 KB cap holds per partition, in the database too
            store.write_plugin_storage("tally", "h1", '"' + "x" * 65536 + '"', chat=-100)
        with pytest.raises(ValueError, match="approved"):
            store.read_plugin_storage("tally", "stale", chat=-100)

        snapshot = await store.plugin_state_snapshot("tally")
        assert sorted(row["chat_id"] for row in snapshot["chat_storage"]) == ["-100", "-200"]
        assert await store.delete_plugin("tally", "h1", "Deleted plugin tally", "2026-12-08T00:00:00+00:00") == "deleted"
        assert store._conn.execute("SELECT COUNT(*) FROM plugin_chat_storage WHERE name = 'tally'").fetchone()[0] == 0
        await store.drop_plugin_storage("other")
        assert store._conn.execute("SELECT COUNT(*) FROM plugin_chat_storage").fetchone()[0] == 0
    finally:
        store.close()


async def test_calls_get_the_storage_of_the_chat_they_came_from(make_app, monkeypatch):
    from dom.plugins.tools import run_tool
    from dom.tools import TurnCtx

    app = make_app()
    sharing(app)
    files = {"main.py": "print('hi')\n", "page/index.html": '<!doctype html><html lang="en"><head><title>T</title>'
             '</head><body><main><h1>T</h1></main></body></html>'}
    row, _ = await approved(app, monkeypatch, MANIFEST, files)
    chats = []

    def run(folder, tool, args, manifest, *, approved_hash, chat=None):
        chats.append(chat)
        return "ok"

    monkeypatch.setattr(app.plugin_runner, "run", run)
    plugin = next(plugin for plugin in await app.plugins.approved() if plugin.manifest.name == "tally")
    for scope, chat_id in (("owner_dm", app.owner_id), ("group", GROUP)):
        ctx = TurnCtx(scope=scope, chat_id=chat_id, sender_id=app.owner_id, home=app.home, store=app.store,
                      owner_id=app.owner_id, app=app)
        assert await run_tool(app, plugin, plugin.manifest.tools[0], {}, ctx) == ("ok", "ok")
    assert chats == [None, GROUP]  # the owner's DM keeps the plugin's one blob; a group gets its own

    state, _ = state_for(app)
    share = await shared(app, state)
    async with client(state) as http:
        _, config = await opened_share(http, init_data(share, FRIEND))
        assert (await call(http, config, {"tool": "count"})).json()["ok"] is True
    assert chats[-1] == GROUP


async def test_forgetting_a_chat_forgets_its_plugin_storage_and_shares(tmp_path):
    store = Store(tmp_path, owner_id=1)
    try:
        await store.stage_plugins([("tally", "h1", '{"storage": true}')])
        await store.set_plugin_status("tally", "h1", "approved")
        store.write_plugin_storage("tally", "h1", '{"votes": 2}', chat=-100)
        store.write_plugin_storage("tally", "h1", '{"votes": 5}', chat=-200)
        await store.create_plugin_share("s1", "tally", -100, "group", "dom", "2026-12-08T00:00:00+00:00",
                                        "2026-12-15T00:00:00+00:00", live_limit=5)
        await store.set_chat_auth_status("-100", "left")
        assert await store.forget_chat(-100)
        assert store.read_plugin_storage("tally", "h1", chat=-100) is None
        assert store.read_plugin_storage("tally", "h1", chat=-200) == '{"votes": 5}'
        assert await store.plugin_share("s1") is None
    finally:
        store.close()
